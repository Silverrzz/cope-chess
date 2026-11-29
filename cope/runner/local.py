from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import chess

from cope.chat import (
    announce_game_finished,
    announce_tournament_finished,
)
from cope.core.san import pv_to_san
from cope.variants import Position, SecretQueenBoard, create_board, get_variant
from cope.variants.secret_queen import SEARCH_WORKERS
from cope.version import app_version
from cope.core.models import (
    AdjudicationConfig,
    ColorSlot,
    EngineRelayAssignment,
    EngineSpec,
    EngineRelayMember,
    EngineRelayTeam,
    GameAssignment,
    GameBenchmarkReference,
    TimeControl,
    TournamentFormat,
    WorkerGameAssignment,
    IncrementTimeControl,
    MoveNodesTimeControl,
    MoveTimeControl,
    MovesToGoTimeControl,
    WorkerResources,
    ENGINE_PROCESS_MEMORY_OVERHEAD_MB,
)
from cope.db import (
    GameAssignmentRecord,
    GameBenchmarkReferenceRecord,
    GameRecord,
    MoveRecord,
    OpeningPositionRecord,
    TournamentRecord,
    WorkerRecord,
    assign_game_to_worker,
    claim_event_fixture_worker,
    connect_database,
    event_fixture_has_worker_permissions,
    event_fixture_worker,
    finish_game,
    get_game_pause_checkpoint,
    get_engine,
    get_game,
    get_game_assignment,
    get_common_benchmark_reference,
    get_opening_position,
    get_tournament,
    list_games,
    list_moves,
    list_tournaments,
    list_worker_event_fixture_candidates,
    list_worker_event_fixtures,
    list_worker_tournament_ids,
    lock_tournament,
    mark_game_assignment_live,
    mark_game_live,
    pause_game_assignment,
    record_move,
    release_event_fixture_worker,
    requeue_resumable_paused_games,
    set_tournament_current_round_at_least,
    set_tournament_status,
    touch_service_heartbeat,
)

from .scheduler import TournamentPreparation, advance_tournament, prepare_scheduled_tournaments
from .commands import process_pending_runner_commands
from cope.db.repo import compact_game_assignment_progress
from .events import (
    publish_stream_event,
    publish_clock_sync,
    publish_engine_info,
    publish_game_move,
    publish_tournament_event,
    set_runner_wake_handler,
    start_event_publisher,
)
from cope.tournament.engine_instance import (
    EngineInstance,
    EngineCommandTransport,
    EngineSearchInfo,
    EngineSearchResult,
)
from cope.tournament.game_runner import GameRunner
from cope.tournament.clock_scaling import (
    applied_clock,
    clock_reference_nps,
    game_calibration,
    resumption_clock_scale,
    restore_scaled_clock,
    shared_clock_scale,
)
from cope.version import app_version
from cope.tournament.game_state import GameState
from cope.tournament.time_control import RuntimeTimeControl, TimeControlCategory
from cope.pgn import PgnGame, render_annotated_pgn, render_ptn
from cope.tournament.tournament import Game


TERMINAL_GAME_STATUSES = {"finished", "abandoned"}
MAX_LEGAL_GAME_PLIES = 17_697
ENGINE_INFO_PUBLISH_INTERVAL_S = 0.5
DEFAULT_MAX_MOVES_DECISIVE_CP = 800
PUZZLE_GAUNTLET_START_LEAD_MS = 250
LOG = logging.getLogger("cope.runner")


@dataclass(frozen=True, slots=True)
class RunnerReport:
    prepared: tuple[TournamentPreparation, ...]
    tournaments_finished: int
    commands_applied: int = 0
    commands_failed: int = 0
    rating_commits_applied: int = 0
    errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RunnerServiceConfig:
    db_path: str | Path
    poll_interval_s: float = 2.0


def run_tournament_service(config: RunnerServiceConfig) -> None:
    LOG.info("service started db=postgresql wake_mode=stream")
    wake = threading.Event()
    set_runner_wake_handler(lambda _event: wake.set())
    start_event_publisher()
    next_progress_compaction = 0.0

    while True:
        wake.clear()
        connection: sqlite3.Connection | None = None
        try:
            connection = connect_database(config.db_path)
            touch_service_heartbeat(
                connection,
                "scheduler",
                app_version(),
            )
            report = run_tournament_matches(connection)
            print_runner_report(report)
            if time.monotonic() >= next_progress_compaction:
                next_progress_compaction = time.monotonic() + 3600.0
                assignments, deleted = compact_game_assignment_progress(connection)
                connection.commit()
                if assignments:
                    LOG.info(
                        "compacted assignment progress assignments=%s removed=%s",
                        assignments,
                        deleted,
                    )
        except Exception:
            LOG.exception("cycle failed")
        finally:
            if connection is not None:
                connection.close()

        wake.wait(timeout=max(config.poll_interval_s, 0.1))


def run_tournament_matches(
    connection: sqlite3.Connection,
) -> RunnerReport:
    from cope.db.events import list_event_tournament_links

    requeued_tournaments = requeue_resumable_paused_games(connection)
    prepared = prepare_scheduled_tournaments(connection)
    tournaments_finished = finish_completed_tournaments(connection)
    command_report = process_pending_runner_commands(connection)
    connection.commit()
    for tournament_id in requeued_tournaments:
        publish_tournament_event(tournament_id)
    started_events = set()
    for result in prepared:
        if result.skipped_reason is None:
            publish_tournament_event(result.tournament_id)
            started_events.update(
                link["event_id"] for link in list_event_tournament_links(connection, tournament_id=result.tournament_id)
            )
    for event_id in started_events:
        publish_stream_event(f"event.{event_id}", "event.changed", {"event_id": event_id})
    if tournaments_finished:
        for tournament in list_tournaments(connection):
            if tournament.status == "finished":
                publish_tournament_event(tournament.id)
    for result in command_report.rating_commits:
        publish_tournament_event(result.tournament_id)

    return RunnerReport(
        prepared=prepared,
        tournaments_finished=tournaments_finished,
        commands_applied=command_report.applied,
        commands_failed=command_report.failed,
        rating_commits_applied=len(command_report.rating_commits),
        errors=command_report.errors,
    )


def finish_completed_tournaments(connection: sqlite3.Connection) -> int:
    tournaments_finished = 0
    from cope.control.queues import dispatch_tournaments

    for tournament in dispatch_tournaments(connection, list_tournaments(connection)):
        if tournament.status != "running":
            continue

        if _finish_tournament_if_complete(connection, tournament):
            tournaments_finished += 1

    return tournaments_finished


def print_runner_report(report: RunnerReport) -> None:
    for result in report.prepared:
        if result.skipped_reason is None:
            LOG.info(
                "prepared tournament id=%s name=%s games=%s",
                result.tournament_id,
                result.tournament_name,
                result.created_games,
            )
        else:
            LOG.warning(
                "skipped tournament id=%s name=%s reason=%s",
                result.tournament_id,
                result.tournament_name,
                result.skipped_reason,
            )

    for error in report.errors:
        LOG.error("runner error: %s", error)

    if report.tournaments_finished:
        LOG.info("finished tournaments count=%s", report.tournaments_finished)
    if report.commands_applied:
        LOG.info(
            "applied runner commands count=%s rating_commits=%s",
            report.commands_applied,
            report.rating_commits_applied,
        )
    if report.commands_failed:
        LOG.warning("failed runner commands count=%s", report.commands_failed)


def _is_secret_queen_swiss(tournament: TournamentRecord) -> bool:
    return tournament.config.variant == "secret-queen" and tournament.config.format == TournamentFormat.SWISS


def next_worker_assignment(
    connection: sqlite3.Connection,
    worker: WorkerRecord,
    *,
    used_resources: tuple[int, int] | None = None,
    excluded_engine_ids: frozenset[int] = frozenset(),
    excluded_game_ids: frozenset[int] = frozenset(),
) -> WorkerGameAssignment | None:
    drain = connection.execute("SELECT draining FROM control_worker_settings WHERE worker_id = ?", (worker.id,)).fetchone()
    if worker.client_draining or (drain is not None and drain["draining"]):
        return None
    available_resources = _worker_available_resources(
        connection,
        worker,
        used_resources=used_resources,
    )
    if available_resources is None:
        return None
    active_event_fixtures = list_worker_event_fixtures(connection, worker.id)
    parallel_swiss = bool(active_event_fixtures)
    worker_busy = used_resources not in {None, (0, 0)}
    for fixture in active_event_fixtures:
        tournament = get_tournament(connection, fixture.tournament_id)
        parallel_swiss = parallel_swiss and tournament is not None and _is_secret_queen_swiss(tournament)
        if tournament is None or tournament.status == "paused" or (tournament.status == "scheduled" and worker_busy):
            continue
        assignment = _next_tournament_worker_assignment(
            connection,
            worker,
            tournament,
            available_resources=available_resources,
            excluded_engine_ids=excluded_engine_ids,
            excluded_game_ids=excluded_game_ids,
            preload_event_engines=tournament.status == "scheduled",
        )
        if assignment is not None:
            return assignment
    if active_event_fixtures and not parallel_swiss:
        return None

    event_candidate_ids = list_worker_event_fixture_candidates(connection, worker.id)
    if event_candidate_ids and worker_busy and not parallel_swiss:
        return None
    for tournament_id in event_candidate_ids:
        tournament = get_tournament(connection, tournament_id)
        if tournament is None or (parallel_swiss and not _is_secret_queen_swiss(tournament)):
            continue
        assignment = _next_tournament_worker_assignment(
            connection,
            worker,
            tournament,
            available_resources=available_resources,
            excluded_engine_ids=excluded_engine_ids,
            excluded_game_ids=excluded_game_ids,
            claim_event_fixture=True,
            preload_event_engines=tournament.status == "scheduled",
        )
        if assignment is not None:
            return assignment
    if active_event_fixtures:
        return None

    allowed_tournament_ids = (
        None
        if worker.tournament_scope == "all"
        else frozenset(list_worker_tournament_ids(connection, worker.id))
    )
    tournaments = list_tournaments(connection, status="running")
    if worker.tournament_scope == "all":
        tournaments = _fair_worker_tournaments(connection, worker.id, tournaments, available_resources)
    for tournament in tournaments:
        if tournament.status != "running":
            continue
        claimed_worker = event_fixture_worker(connection, tournament.id)
        if claimed_worker is not None and claimed_worker.worker_id != worker.id:
            continue
        if claimed_worker is None and event_fixture_has_worker_permissions(
            connection,
            tournament.id,
        ):
            continue
        if (
            allowed_tournament_ids is not None
            and tournament.id not in allowed_tournament_ids
        ):
            continue
        assignment = _next_tournament_worker_assignment(
            connection,
            worker,
            tournament,
            available_resources=available_resources,
            excluded_engine_ids=excluded_engine_ids,
            excluded_game_ids=excluded_game_ids,
        )
        if assignment is not None:
            return assignment

    return None


def _fair_worker_tournaments(
    connection: sqlite3.Connection,
    worker_id: int,
    tournaments: tuple[TournamentRecord, ...],
    available_resources: tuple[int, int, int],
) -> list[TournamentRecord]:
    tournaments = [
        tournament for tournament in tournaments
        if tournament.status == "running" and not tournament.config.exclude_from_all_workers
    ]
    if not tournaments:
        return []
    active = {
        int(row["tournament_id"]): int(row["games"])
        for row in connection.execute(
            """
            SELECT games.tournament_id, COUNT(*) AS games
            FROM game_assignments
            JOIN games ON games.id = game_assignments.game_id
            WHERE game_assignments.worker_id = ?
              AND game_assignments.status IN ('assigned', 'acked', 'live')
              AND games.status IN ('assigned', 'live')
            GROUP BY games.tournament_id
            """,
            (worker_id,),
        )
    }
    resources = {
        tournament.id: _tournament_required_resources(connection, tournament)
        for tournament in tournaments
    }
    cheapest_per_thread = min(resource.hash_mb / resource.threads for resource in resources.values())
    available_threads, available_memory, physical_threads = available_resources

    def allocation_order(tournament):
        resource = resources[tournament.id]
        threads = physical_threads if tournament.config.clock_reference_hardware_key else available_threads
        remaining_threads = max(0, threads - resource.threads)
        remaining_memory = max(0, available_memory - resource.hash_mb)
        stranded_threads = max(0, remaining_threads - int(remaining_memory / cheapest_per_thread))
        return stranded_threads, active.get(tournament.id, 0) * resource.threads

    return sorted(tournaments, key=allocation_order)


def _next_tournament_worker_assignment(
    connection: sqlite3.Connection,
    worker: WorkerRecord,
    tournament: TournamentRecord,
    *,
    available_resources: tuple[int, int, int],
    excluded_engine_ids: frozenset[int],
    excluded_game_ids: frozenset[int],
    claim_event_fixture: bool = False,
    preload_event_engines: bool = False,
) -> WorkerGameAssignment | None:
    if tournament.status not in {"running", "scheduled"}:
        return None
    if tournament.config.exclude_from_all_workers and (
        worker.tournament_scope != "selected"
        or tournament.id not in list_worker_tournament_ids(connection, worker.id)
    ):
        return None
    if (
        tournament.config.concurrency > 0
        and _active_game_count(connection, tournament.id) >= tournament.config.concurrency
    ):
        return None
    if worker.hw is None:
        return None
    if tournament.config.variant == "secret-queen" and worker.app_commit != app_version():
        return None
    game = _next_playable_game_for_worker(
        connection,
        tournament.id,
        worker,
        excluded_engine_ids=excluded_engine_ids,
        excluded_game_ids=excluded_game_ids,
    )
    if game is None:
        return None
    runtime_engines = _assignment_engines(connection, game)
    engines = (
        _assignment_engines(
            connection,
            game,
            preload_event_engines=True,
        )
        if preload_event_engines
        else runtime_engines
    )
    validate_event_roster = claim_event_fixture or preload_event_engines
    compatibility_engines = (
        _assignment_engines(
            connection,
            game,
            preload_event_engines=True,
        )
        if validate_event_roster and not preload_event_engines
        else engines
    )
    if excluded_engine_ids.intersection(compatibility_engines):
        return None
    if not _worker_has_local_engines(
        connection,
        worker.id,
        tuple(compatibility_engines.values()),
    ):
        return None
    if tournament.config.variant == "tak" and any(
        connection.execute(
            "SELECT 1 FROM engine_variant_capabilities WHERE build_hash = ? AND variant = 'tak' AND status = 'supported'",
            (engine.build_hash,),
        ).fetchone() is None
        for engine in runtime_engines.values()
    ):
        return None
    required_resources = _tournament_required_resources(
        connection,
        tournament,
        engine_count=len(runtime_engines),
        participant_engine_ids=(game.white_engine_id, game.black_engine_id),
    )
    capacity_required = (
        _event_preload_required_resources(
            connection,
            tournament,
            compatibility_engines,
        )
        if validate_event_roster
        else required_resources
    )
    available_threads, available_hash_mb, available_physical_threads = available_resources
    if tournament.config.clock_reference_hardware_key is not None:
        available_threads = available_physical_threads
    if (
        available_threads < capacity_required.threads
        or available_hash_mb < capacity_required.hash_mb
    ):
        return None
    managed_engines = tuple(
        engine
        for engine in engines.values()
        if engine.distribution == "managed"
    )
    if tournament.config.clock_reference_hardware_key is not None:
        reference_nps = clock_reference_nps(connection, tournament, runtime_engines)
        if reference_nps is None:
            return None
        benchmark_reference = GameBenchmarkReferenceRecord(
            hardware_key=tournament.config.clock_reference_hardware_key,
            engine_nps=reference_nps,
        ) if reference_nps else None
    else:
        benchmark_reference = get_common_benchmark_reference(connection, managed_engines) if managed_engines else None
    if managed_engines and benchmark_reference is None:
        return None
    claimed = None
    if claim_event_fixture:
        claimed = claim_event_fixture_worker(connection, tournament.id, worker.id)
        if claimed is None:
            return None
    set_tournament_current_round_at_least(connection, tournament.id, game.round)
    assignment_record = assign_game_to_worker(
        connection,
        game_id=game.id,
        assignment_key=secrets.token_urlsafe(24),
        worker_id=worker.id,
    )
    if assignment_record is None:
        if claimed is not None:
            release_event_fixture_worker(connection, tournament.id, worker.id)
        return None
    opening = get_opening_position(connection, game.opening_id)
    LOG.info(
        "claimed game worker_id=%s assignment_id=%s game_id=%s tournament=%s round=%s event_preload=%s",
        worker.id,
        assignment_record.id,
        game.id,
        tournament.name,
        game.round,
        preload_event_engines,
    )
    return _worker_assignment_payload(
        connection,
        tournament,
        game,
        assignment_record,
        opening,
        engines,
        required_resources,
        benchmark_reference,
    )


def mark_worker_assignment_live(
    connection: sqlite3.Connection,
    assignment_id: int,
) -> None:
    assignment = get_game_assignment(connection, assignment_id)
    if assignment is None:
        raise RuntimeError(f"unknown assignment {assignment_id}")
    if assignment.status not in {"assigned", "acked", "live"}:
        raise RuntimeError(
            f"assignment {assignment_id} is no longer active ({assignment.status})"
        )
    mark_game_assignment_live(connection, assignment.id)
    mark_game_live(connection, assignment.game_id)


def _puzzle_gauntlet_puzzle_id(
    connection: sqlite3.Connection,
    tournament_id: int,
    game_id: int,
) -> int | None:
    row = connection.execute(
        """
        SELECT attempt.puzzle_id
        FROM puzzle_gauntlet_attempts attempt
        JOIN puzzle_gauntlet_events gauntlet ON gauntlet.event_id = attempt.event_id
        WHERE gauntlet.tournament_id = ? AND attempt.game_id = ?
        """,
        (tournament_id, game_id),
    ).fetchone()
    return None if row is None else int(row["puzzle_id"])


def _start_puzzle_gauntlet_round(
    connection: sqlite3.Connection,
    assignment_id: int,
    tournament_id: int,
    puzzle_id: int,
) -> datetime:
    mark_game_assignment_live(connection, assignment_id)
    connection.commit()
    while True:
        readiness = connection.execute(
            """
            SELECT COUNT(*) FILTER (
                     WHERE game.status NOT IN ('finished', 'abandoned')
                   ) AS total,
                   COUNT(*) FILTER (
                     WHERE game.status NOT IN ('finished', 'abandoned')
                       AND assignment.status = 'live'
                   ) AS ready,
                   MAX(game.status) FILTER (WHERE assignment.id = ?) AS game_status,
                   MIN(game.started_at) FILTER (WHERE assignment.id = ?) AS starts_at,
                   (SELECT status FROM tournaments WHERE id = ?) AS tournament_status,
                   (SELECT status FROM game_assignments WHERE id = ?) AS assignment_status
            FROM puzzle_gauntlet_attempts attempt
            JOIN games game ON game.id = attempt.game_id
            LEFT JOIN game_assignments assignment ON assignment.game_id = game.id
            WHERE attempt.puzzle_id = ?
            """,
            (assignment_id, assignment_id, tournament_id, assignment_id, puzzle_id),
        ).fetchone()
        total = 0 if readiness is None else int(readiness["total"])
        ready = 0 if readiness is None else int(readiness["ready"])
        game_status = None if readiness is None else readiness["game_status"]
        tournament_status = None if readiness is None else readiness["tournament_status"]
        assignment_status = None if readiness is None else readiness["assignment_status"]
        if total == 0 or tournament_status not in {"running", "paused"}:
            raise RuntimeError("puzzle gauntlet round is no longer active")
        if assignment_status not in {"assigned", "acked", "live"}:
            raise RuntimeError("puzzle gauntlet assignment was withdrawn")
        if game_status not in {"assigned", "live"}:
            raise RuntimeError("puzzle gauntlet game is no longer active")
        # A peer may finish before this runner observes the release. Read this
        # attempt's start directly; retries get a fresh start without moving the
        # clocks of engines already searching or waiting on completed peers.
        if tournament_status == "running" and game_status == "live":
            starts_at = readiness["starts_at"]
            if starts_at is None:
                raise RuntimeError("puzzle gauntlet round has no synchronized start time")
            synchronized_start = datetime.fromisoformat(str(starts_at))
            connection.commit()
            delay = (synchronized_start - datetime.now(UTC)).total_seconds()
            if delay > 0:
                time.sleep(delay)
            return synchronized_start
        if tournament_status == "running" and ready == total:
            from cope.events.puzzle_gauntlet import release_puzzle_gauntlet_round

            release_status = release_puzzle_gauntlet_round(
                connection,
                tournament_id,
                puzzle_id,
            )
            if release_status == "waiting":
                connection.rollback()
                time.sleep(0.05)
                continue
            if release_status != "ready":
                raise RuntimeError("puzzle gauntlet round is no longer active")
            starts_at = datetime.now(UTC) + timedelta(
                milliseconds=PUZZLE_GAUNTLET_START_LEAD_MS
            )
            connection.execute(
                """
                UPDATE games
                SET status = 'live', started_at = ?
                WHERE status = 'assigned'
                  AND id IN (
                    SELECT game_id FROM puzzle_gauntlet_attempts WHERE puzzle_id = ?
                  )
                """,
                (starts_at.isoformat(timespec="milliseconds"), puzzle_id),
            )
            connection.commit()
            continue
        connection.rollback()
        time.sleep(0.05)


def run_worker_assignment_game(
    connection: sqlite3.Connection,
    assignment: WorkerGameAssignment,
    transport: EngineCommandTransport,
    *,
    progress_handler: Callable[
        [str, str, str, str, int | None, int | None, dict | None],
        None,
    ] | None = None,
    pause_requested: Callable[[], bool] | None = None,
) -> bool:
    def progress(
        stage: str,
        substage: str,
        status: str,
        detail: str,
        current: int | None = None,
        total: int | None = None,
        metadata: dict | None = None,
    ) -> None:
        if progress_handler is not None:
            progress_handler(
                stage,
                substage,
                status,
                detail,
                current,
                total,
                metadata,
            )

    _validated_assignment_record(connection, assignment)
    game_record = _validated_game(connection, assignment.assignment.game_id)
    tournament = _validated_tournament(connection, game_record.tournament_id)
    puzzle_gauntlet_puzzle_id = _puzzle_gauntlet_puzzle_id(
        connection,
        tournament.id,
        game_record.id,
    )

    def should_pause() -> bool:
        if pause_requested is None or not pause_requested():
            return False
        current = get_tournament(connection, tournament.id)
        connection.commit()
        return current is not None and current.status == "paused"

    opening = get_opening_position(connection, game_record.opening_id)
    board = (
        SecretQueenBoard(files=_secret_queen_files(connection, game_record))
        if tournament.config.variant == "secret-queen"
        else _starting_board(opening, variant=tournament.config.variant)
    )
    if (assignment.variant, assignment.rules_revision) != (tournament.config.variant, tournament.config.rules_revision):
        raise RuntimeError("Assignment variant does not match the tournament")
    recorded_moves = list_moves(connection, game_record.id)
    checkpoint = get_game_pause_checkpoint(connection, game_record.id)
    opening_moves = () if opening is None else opening.moves
    if assignment.initial_fen != board.fen():
        raise RuntimeError("assignment opening start position does not match the game")
    if assignment.opening_moves != opening_moves:
        raise RuntimeError("assignment opening moves do not match the game")
    _validate_new_game_attempt(recorded_moves, checkpoint is not None)
    if recorded_moves:
        for recorded_move in recorded_moves:
            move = board.parse_uci(recorded_move.uci)
            if move not in board.legal_moves or recorded_move.ply != board.ply() + 1:
                raise RuntimeError(
                    f"pause checkpoint move history is invalid at ply {recorded_move.ply}"
                )
            board.push(move)
            if isinstance(board, SecretQueenBoard) and recorded_move.position_fen != board.fen(en_passant="fen"):
                raise RuntimeError(f"Secret Queen position history is invalid at ply {recorded_move.ply}")
        if checkpoint is None:
            raise RuntimeError("resumed game is missing its pause checkpoint")
        checkpoint_ply = int(checkpoint.state.get("ply", -1))
        checkpoint_fen = str(checkpoint.state.get("fen", ""))
        if checkpoint.state.get("variant", tournament.config.variant) != tournament.config.variant or checkpoint.state.get("rules_revision", "chess1") != tournament.config.rules_revision:
            raise RuntimeError("Pause checkpoint variant does not match the tournament")
        if checkpoint_ply != board.ply() or checkpoint_fen != board.fen():
            raise RuntimeError("pause checkpoint does not match the recorded game position")
    connection.commit()
    LOG.info(
        "starting game assignment_id=%s game_id=%s tournament=%s round=%s opening=%s",
        assignment.assignment.assignment_id,
        game_record.id,
        tournament.name,
        game_record.round,
        None if opening is None else opening.name,
    )
    progress(
        "startup",
        "runtime_create",
        "running",
        "Creating the synchronized engine runtime",
    )

    runtime_time_control = _runtime_time_control(tournament.config.time_control)
    white_control = black_control = runtime_time_control
    calibration = None
    clock_scale = None
    if tournament.config.clock_reference_hardware_key is not None:
        calibration = game_calibration(connection, game_record.id, assignment.assignment.assignment_key)
        connection.commit()
        if calibration is None or calibration["reference_hardware_key"] != tournament.config.clock_reference_hardware_key:
            raise RuntimeError("Hardware-scaled assignment is missing its pinned clocks")
        clock_scale = shared_clock_scale(calibration)
        white_control = black_control = _runtime_time_control(applied_clock(calibration, "white", tournament.config.time_control))
        progress(
            "benchmark", "clock_calibration", "completed", "Applied pinned hardware-scaled clocks",
            metadata={key: value for key, value in calibration.items() if key not in {"game_id", "assignment_key"}},
        )
    relay = assignment.assignment.engine_relay
    runtime_engine_ids = {
        *assignment.assignment.slots.values(),
        *(
            member.engine_id
            for team in (() if relay is None else relay.teams.values())
            for member in team.members
        ),
    }
    if relay is not None and relay.kibitzer is not None:
        runtime_engine_ids.add(relay.kibitzer.engine_id)
    engine_instances = {
        engine_id: EngineInstance(
            engine_id,
            transport,
            options=_engine_options(assignment, engine_id),
            protocol=get_variant(assignment.variant).engine_protocol,
        )
        for engine_id in runtime_engine_ids
    }
    white_member = (
        _relay_member_for_moves(relay.teams[ColorSlot.WHITE], 0)
        if relay is not None
        else None
    )
    black_member = (
        _relay_member_for_moves(relay.teams[ColorSlot.BLACK], 0)
        if relay is not None
        else None
    )
    white = engine_instances[
        white_member.engine_id if white_member is not None else game_record.white_engine_id
    ]
    black = engine_instances[
        black_member.engine_id if black_member is not None else game_record.black_engine_id
    ]
    kibitzer = (
        engine_instances[relay.kibitzer.engine_id]
        if relay is not None and relay.kibitzer is not None
        else None
    )
    game = Game(
        id=game_record.id,
        white=white,
        black=black,
        state=GameState(board=board),
        white_tm=white_control.create_manager(),
        black_tm=black_control.create_manager(),
    )
    if checkpoint is not None:
        white_clock = checkpoint.state.get("white_clock")
        black_clock = checkpoint.state.get("black_clock")
        if not isinstance(white_clock, dict) or not isinstance(black_clock, dict):
            raise RuntimeError("pause checkpoint clock state is invalid")
        if clock_scale is not None:
            adjustment = resumption_clock_scale(checkpoint.state.get("shared_clock_scale"), clock_scale)
            white_clock = restore_scaled_clock(white_clock, adjustment)
            black_clock = restore_scaled_clock(black_clock, adjustment)
        game.white_tm.restore(white_clock)
        game.black_tm.restore(black_clock)
    relay_engine_data = _relay_engine_data(relay)
    live_reporter = _LiveGameReporter(
        tournament.id,
        game_record.id,
        game,
        white,
        black,
        relay_engine_data=relay_engine_data,
    )
    if relay is None:
        white.set_info_listener(live_reporter.publish_white_engine_info)
        black.set_info_listener(live_reporter.publish_black_engine_info)
    else:
        for color, team in relay.teams.items():
            side = color.name.lower()
            for member in team.members:
                engine = engine_instances[member.engine_id]
                engine.set_info_listener(
                    lambda line, info, side=side, engine=engine: live_reporter.publish_engine_info(
                        side,
                        engine,
                        line,
                        info,
                    )
                )
    runner = GameRunner(
        game,
        on_clock_sync=live_reporter.publish_clock_sync,
        lag_compensation_ms=tournament.config.lag_compensation_ms,
        use_worker_search_clock=puzzle_gauntlet_puzzle_id is None,
        use_latest_info_move_on_timeout=puzzle_gauntlet_puzzle_id is not None,
        search_until_timeout=puzzle_gauntlet_puzzle_id is not None,
    )
    hand_brain = relay is not None and relay.mode == "hand_brain"
    if hand_brain:
        from cope.tournament.hand_brain import HandBrainRunner

        def publish_phase(hb, side, role, engine_id, running, remaining):
            clocks = {str(key): max(0, _clock_time_ms(clock) or 0) for key, clock in hb.clocks.items()}
            if remaining is not None:
                clocks[str(engine_id)] = max(0, remaining)
            brain_move = hb.brain_move.uci() if hb.brain_move is not None else None
            for metadata in relay_engine_data.values():
                metadata["brain_move"] = brain_move
            publish_clock_sync(tournament.id, {
                "tournament_id": tournament.id, "game_id": game_record.id,
                "active_side": side, "active_engine_id": engine_id, "phase": role,
                "brain_move": brain_move, "engine_clocks_ms": clocks, "running": running,
                "clocks_ms": _live_clock_payload(game, side, remaining),
            })
            if not running:
                engine = engine_instances[engine_id]
                result = engine.get_last_search_result()
                if result is not None:
                    root_fen = board.fen()
                    info = {key: value for key, value in asdict(result).items() if key not in {"bestmove"}}
                    connection.execute(
                        "INSERT INTO hand_brain_searches (game_id, ply, engine_id, role, side, root_fen, bestmove, analysis, clocks) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (game_id, ply, engine_id) DO UPDATE SET role = EXCLUDED.role, side = EXCLUDED.side, root_fen = EXCLUDED.root_fen, bestmove = EXCLUDED.bestmove, analysis = EXCLUDED.analysis, clocks = EXCLUDED.clocks",
                        (game_record.id, board.ply(), engine_id, role, side, root_fen, result.bestmove.uci(), json.dumps(info), json.dumps(clocks)),
                    )
                    connection.commit()
                    live_reporter.publish_final_engine_info(side, engine, result, root_fen)

        runner = HandBrainRunner(
            game,
            relay,
            engine_instances,
            runtime_time_control,
            on_phase=publish_phase,
            lag_compensation_ms=0,
            searchmoves_first_ids=(
                engine_id
                for engine_id, spec in assignment.engines.items()
                if spec.name == "PZChessBot"
            ),
        )
        if checkpoint is not None:
            clocks = checkpoint.state.get("engine_clocks")
            if not isinstance(clocks, dict):
                raise RuntimeError("hand and brain checkpoint is missing its four engine clocks")
            runner.restore(clocks)
    progress(
        "startup",
        "runtime_create",
        "completed",
        "Created both engine runtime controllers",
    )
    progress(
        "startup",
        "engine_initialize",
        "running",
        "Starting both engines and synchronizing their UCI configuration",
        current=0,
        total=len(engine_instances),
    )
    runner.prepare_game(engine_instances.values())
    progress(
        "startup",
        "engine_initialize",
        "completed",
        "Every assigned engine passed UCI initialization and readiness checks",
        current=len(engine_instances),
        total=len(engine_instances),
    )
    opening_label = "Start position" if opening is None else opening.name or "Configured opening"
    progress(
        "opening",
        "opening_select",
        "running",
        f"Selecting {opening_label}",
        current=0,
        total=max(len(opening_moves), 1),
        metadata={
            "start_fen": assignment.initial_fen,
            "opening": opening_label,
            "book_plies": len(opening_moves),
        },
    )
    if not isinstance(board, SecretQueenBoard):
        for engine in engine_instances.values():
            engine.prepare_position(board)
    progress(
        "opening",
        "opening_start_position",
        "completed",
        f"Both engines initialized at the start position for {opening_label}",
        current=0,
        total=max(len(opening_moves), 1),
        metadata={"fen": board.fen()},
    )
    moves = list(recorded_moves)
    opening_moves_to_apply = () if recorded_moves else opening_moves
    for book_index, uci in enumerate(opening_moves_to_apply, start=1):
        progress(
            "opening",
            "opening_move",
            "running",
            f"Playing opening book move {book_index}/{len(opening_moves_to_apply)}: {uci}",
            current=book_index - 1,
            total=len(opening_moves_to_apply),
            metadata={"move": uci, "book_ply": book_index},
        )
        move = board.parse_uci(uci)
        if move not in board.legal_moves:
            raise RuntimeError(
                f"opening move {uci} is illegal at book ply {book_index}"
            )
        board_before_move = board.copy(stack=False)
        side_to_move = board.turn
        board.push(move)
        game.state.update_from_board()
        for engine in engine_instances.values():
            engine.prepare_position(board)
        clock = game.white_tm if side_to_move == chess.WHITE else game.black_tm
        clock_after_ms = _clock_time_ms(clock)
        move_record = record_move(
            connection,
            game_id=game_record.id,
            assignment_id=assignment.assignment.assignment_id,
            assignment_key=assignment.assignment.assignment_key,
            ply=board.ply(),
            uci=uci,
            san=board_before_move.san(move),
            is_book=True,
            time_ms=0,
            clock_after_ms=clock_after_ms if clock_after_ms is not None else 0,
        )
        moves.append(move_record)
        connection.commit()
        publish_game_move(
            tournament.id,
            game_record.id,
            board.ply(),
            move=asdict(move_record),
            clocks_ms=_live_clock_payload(
                game,
                "white" if side_to_move == chess.WHITE else "black",
                clock_after_ms,
            ),
        )
        progress(
            "opening",
            "opening_move",
            "completed",
            f"Applied opening book move {book_index}/{len(opening_moves_to_apply)}: {uci}",
            current=book_index,
            total=len(opening_moves_to_apply),
            metadata={
                "move": uci,
                "book_ply": book_index,
                "game_ply": board.ply(),
                "fen": board.fen(),
                "clocks_started": False,
            },
        )
    progress(
        "opening",
        "opening_moves",
        "completed",
        (
            f"Restored {len(recorded_moves)} recorded plies from the pause checkpoint"
            if recorded_moves
            else f"Completed {len(opening_moves_to_apply)} book plies for {opening_label}; clocks remain stopped"
        ),
        current=len(recorded_moves) if recorded_moves else len(opening_moves_to_apply),
        total=max(len(recorded_moves) if recorded_moves else len(opening_moves_to_apply), 1),
        metadata={
            "fen": board.fen(),
            "book_plies": sum(1 for move in moves if move.is_book),
            "clocks_started": False,
        },
    )

    puzzle_gauntlet_deadline: datetime | None = None
    if puzzle_gauntlet_puzzle_id is None:
        mark_worker_assignment_live(connection, assignment.assignment.assignment_id)
    else:
        progress(
            "play",
            "round_sync",
            "running",
            "Waiting for every puzzle engine to be ready",
        )
        synchronized_start = _start_puzzle_gauntlet_round(
            connection,
            assignment.assignment.assignment_id,
            tournament.id,
            puzzle_gauntlet_puzzle_id,
        )
        time_control = tournament.config.time_control
        if isinstance(time_control, MoveTimeControl):
            puzzle_gauntlet_deadline = synchronized_start + timedelta(
                milliseconds=time_control.move_time_ms
            )
        progress(
            "play",
            "round_sync",
            "completed",
            "Every puzzle engine is ready and the shared clock has started",
        )
    _validated_assignment_record(connection, assignment)
    connection.commit()
    publish_tournament_event(tournament.id)
    progress(
        "play",
        "game_live",
        "running",
        "Engines are synchronized and move play is starting",
        current=board.ply(),
        total=max(assignment.max_plies, board.ply(), 1),
    )

    adjudicated = (
        None
        if game.state.is_finished()
        else _adjudication_result(tournament.config.adjudication, moves)
    )
    if (
        kibitzer is not None
        and not game.state.is_finished()
        and adjudicated is None
        and board.ply() < assignment.max_plies
        and not should_pause()
    ):
        _start_kibitzer_search(kibitzer, board, live_reporter)
    while (
        not game.state.is_finished()
        and adjudicated is None
        and board.ply() < assignment.max_plies
    ):
        if should_pause():
            break
        side_to_move = board.turn
        side_label = "White" if side_to_move == chess.WHITE else "Black"
        if relay is not None and not hand_brain:
            color = ColorSlot.WHITE if side_to_move == chess.WHITE else ColorSlot.BLACK
            team = relay.teams[color]
            member = _relay_member_for_moves(
                team,
                _relay_moves_played(moves, color),
            )
            engine = engine_instances[member.engine_id]
            if side_to_move == chess.WHITE:
                game.white = engine
            else:
                game.black = engine
        else:
            engine = white if side_to_move == chess.WHITE else black
        board_before_move = board.copy(stack=False)
        clock = game.white_tm if side_to_move == chess.WHITE else game.black_tm
        if puzzle_gauntlet_deadline is not None:
            remaining_ms = max(
                1,
                round((puzzle_gauntlet_deadline - datetime.now(UTC)).total_seconds() * 1000),
            )
            clock_state = clock.snapshot()
            clock_state["remaining_move_time"] = remaining_ms
            clock.restore(clock_state)
        try:
            move = runner.run_next_move()
        finally:
            if kibitzer is not None:
                kibitzer.stop_search(wait=True)
        if move is None:
            break
        if hand_brain:
            engine = runner.last_engine
            clock = game.white_tm if side_to_move == chess.WHITE else game.black_tm
        search = engine.get_last_search_result()
        if search is not None and search.info_line is not None:
            live_reporter.publish_final_engine_info(
                side_label.lower(),
                engine,
                search,
                board_before_move.fen(),
            )
        clock_after_ms = _clock_time_ms(clock)
        move_record = record_move(
            connection,
            game_id=game_record.id,
            assignment_id=assignment.assignment.assignment_id,
            assignment_key=assignment.assignment.assignment_key,
            ply=board.ply(),
            uci=move.uci(),
            san=board_before_move.san(move),
            eval_cp=None if search is None else search.eval_cp,
            eval_mate=None if search is None else search.eval_mate,
            score_bound=None if search is None else search.score_bound,
            depth=None if search is None else search.depth,
            seldepth=None if search is None else search.seldepth,
            nodes=None if search is None else search.nodes,
            nps=None if search is None else search.nps,
            hashfull=None if search is None else search.hashfull,
            pv=None if search is None else search.pv,
            info_line=None if search is None else search.info_line,
            time_ms=0 if search is None else search.time_ms,
            clock_after_ms=clock_after_ms if clock_after_ms is not None else 0,
            engine_version_id=int(engine.get_name()),
            position_fen=board.fen(en_passant="fen") if isinstance(board, SecretQueenBoard) else None,
        )
        moves.append(move_record)
        connection.commit()
        if not game.state.is_finished():
            adjudicated = _adjudication_result(tournament.config.adjudication, moves)
        publish_game_move(
            tournament.id,
            game_record.id,
            board.ply(),
            move=asdict(move_record),
            clocks_ms=_live_clock_payload(
                game,
                side_label.lower(),
                clock_after_ms,
            ),
        )
        if board.ply() <= 10 or board.ply() % 10 == 0:
            LOG.debug(
                "recorded move game_id=%s ply=%s move=%s",
                game_record.id,
                board.ply(),
                move.uci(),
            )
        if (
            kibitzer is not None
            and not game.state.is_finished()
            and adjudicated is None
            and board.ply() < assignment.max_plies
            and not should_pause()
        ):
            _start_kibitzer_search(kibitzer, board, live_reporter)

    if kibitzer is not None:
        kibitzer.stop_search(wait=True)
    paused = (
        should_pause()
        and not game.state.is_finished()
        and adjudicated is None
        and board.ply() < assignment.max_plies
    )
    if paused:
        pause_game_assignment(
            connection,
            assignment.assignment.assignment_id,
            assignment.assignment.assignment_key,
            {
                "version": 1,
                "variant": tournament.config.variant,
                "rules_revision": tournament.config.rules_revision,
                "ply": board.ply(),
                "fen": board.fen(),
                **({"engine_clocks": runner.snapshot()} if hand_brain else {}),
                "white_clock": game.white_tm.snapshot(),
                "black_clock": game.black_tm.snapshot(),
                **({
                    "shared_clock_scale": [clock_scale.numerator, clock_scale.denominator],
                } if clock_scale is not None else {}),
            },
        )
        connection.commit()
        progress(
            "play",
            "game_paused",
            "completed",
            f"Paused after ply {board.ply()} with position and clocks preserved",
            current=board.ply(),
            total=max(assignment.max_plies, board.ply(), 1),
            metadata={"fen": board.fen(), "plies": board.ply()},
        )
        publish_tournament_event(tournament.id)
        LOG.info(
            "paused game assignment_id=%s game_id=%s plies=%s",
            assignment.assignment.assignment_id,
            game_record.id,
            board.ply(),
        )
        return False
    _validated_assignment_record(connection, assignment)
    connection.commit()
    progress(
        "play",
        "game_complete",
        "completed",
        f"Move play stopped after {board.ply()} plies",
        current=board.ply(),
        total=max(assignment.max_plies, board.ply(), 1),
    )
    progress(
        "conclude",
        "result",
        "running",
        "Determining the final game result and termination",
        current=board.ply(),
        total=max(assignment.max_plies, board.ply(), 1),
    )
    if adjudicated is not None:
        result, termination = adjudicated
    elif not game.state.is_finished():
        result, termination = _max_moves_result(tournament, moves)
    else:
        result = game.state.get_result()
        termination = game.state.get_details() or "unknown"

    progress(
        "conclude",
        "pgn",
        "running",
        f"Building {'PTN' if assignment.variant == 'tak' else 'PGN'} for {len(moves)} recorded plies",
        current=len(moves),
        total=max(len(moves), 1),
    )
    pgn = _build_pgn(connection, tournament, game_record, opening, moves, result, termination, calibration)
    progress(
        "conclude",
        "persist",
        "running",
        f"Persisting result {result} ({termination})",
    )
    finish_game(
        connection,
        game_record.id,
        result=result,
        termination=termination,
        pgn=pgn,
        donor_threads=assignment.required_resources.threads,
    )
    if game_record.record_eligible:
        announce_game_finished(
            connection,
            tournament,
            game_record,
            result=result,
            termination=termination,
        )
    _finish_tournament_if_complete(connection, tournament)
    connection.commit()
    progress(
        "conclude",
        "persist",
        "completed",
        f"Game concluded with result {result} after {len(moves)} plies",
        current=len(moves),
        total=max(len(moves), 1),
        metadata={"result": result, "termination": termination, "plies": len(moves)},
    )
    LOG.info(
        "finished game assignment_id=%s game_id=%s result=%s termination=%s plies=%s",
        assignment.assignment.assignment_id,
        game_record.id,
        result,
        termination,
        len(moves),
    )
    publish_tournament_event(tournament.id)
    if hand_brain:
        from cope.runner.events import publish_stream_event
        publish_stream_event(f"event.{relay.event_id}", "event.changed", {"event_id": relay.event_id})
    return True


def _relay_member_for_moves(
    team: EngineRelayTeam,
    moves_played: int,
) -> EngineRelayMember:
    return team.members[moves_played % len(team.members)]


def _wait_for_worker_search_start(engine: EngineInstance, timeout_s: float = 2.0) -> None:
    if not engine.uses_worker_search_clock():
        return
    deadline = time.monotonic() + timeout_s
    while engine.is_searching() and engine.get_worker_search_elapsed_ms() is None:
        if time.monotonic() >= deadline:
            return
        time.sleep(0.005)


def _start_kibitzer_search(
    kibitzer: EngineInstance,
    board: chess.Board,
    live_reporter: _LiveGameReporter,
) -> None:
    kibitzer_board = board.copy(stack=False)
    kibitzer_root_fen = kibitzer_board.fen()
    kibitzer.set_info_listener(
        lambda line, info: live_reporter.publish_engine_info(
            "kibitzer",
            kibitzer,
            line,
            info,
            root_fen=kibitzer_root_fen,
        )
    )
    kibitzer.start_search(kibitzer_board, "go infinite")
    _wait_for_worker_search_start(kibitzer)


def _relay_moves_played(
    moves: Sequence[MoveRecord],
    color: ColorSlot,
) -> int:
    white = color == ColorSlot.WHITE
    return sum(
        1
        for move in moves
        if not move.is_book and ((move.ply % 2 == 1) == white)
    )


def _relay_engine_data(relay) -> dict[int, dict[str, Any]]:
    if relay is None:
        return {}
    return {
        member.engine_id: {
            "relay_team_id": team.team_id,
            "relay_team_name": team.name,
            "relay_position": index,
            "relay_threads": member.threads,
            "relay_hash_mb": member.hash_mb,
            **({"role": "hand" if index == int(not relay.role_swap) else "brain"} if relay.mode == "hand_brain" else {}),
        }
        for team in relay.teams.values()
        for index, member in enumerate(team.members)
    }


class _LiveGameReporter:
    def __init__(
        self,
        tournament_id: int,
        game_id: int,
        game: Game,
        white: EngineInstance,
        black: EngineInstance,
        relay_engine_data: dict[int, dict[str, Any]] | None = None,
    ):
        self._tournament_id = tournament_id
        self._game_id = game_id
        self._game = game
        self._white = white
        self._black = black
        self._relay_engine_data = relay_engine_data or {}
        self._last_engine_info_at = {"white": 0.0, "black": 0.0, "kibitzer": 0.0}

    def publish_white_engine_info(self, line: str, info: EngineSearchInfo) -> None:
        self._publish_engine_info("white", self._white, line, info)

    def publish_black_engine_info(self, line: str, info: EngineSearchInfo) -> None:
        self._publish_engine_info("black", self._black, line, info)

    def publish_engine_info(
        self,
        side: str,
        engine: EngineInstance,
        line: str,
        info: EngineSearchInfo,
        *,
        root_fen: str | None = None,
    ) -> None:
        self._publish_engine_info(side, engine, line, info, root_fen=root_fen)

    def publish_final_engine_info(
        self,
        side: str,
        engine: EngineInstance,
        result: EngineSearchResult,
        root_fen: str,
    ) -> None:
        self._publish_engine_info(
            side,
            engine,
            result.info_line or "",
            EngineSearchInfo(
                eval_cp=result.eval_cp,
                eval_mate=result.eval_mate,
                score_bound=result.score_bound,
                depth=result.depth,
                seldepth=result.seldepth,
                nodes=result.nodes,
                nps=result.nps,
                hashfull=result.hashfull,
                time_ms=result.time_ms,
                pv=result.pv,
            ),
            force=True,
            root_fen=root_fen,
            submitted_move=result.bestmove.uci(),
        )

    def publish_clock_sync(
        self,
        side_to_move: chess.Color,
        running: bool,
        active_remaining_ms: int | None,
    ) -> None:
        side = "white" if side_to_move == chess.WHITE else "black"
        publish_clock_sync(
            self._tournament_id,
            {
                "tournament_id": self._tournament_id,
                "game_id": self._game_id,
                "active_side": side,
                "running": running,
                "clocks_ms": _live_clock_payload(self._game, side, active_remaining_ms),
            },
        )

    def _publish_engine_info(
        self,
        side: str,
        engine: EngineInstance,
        line: str,
        info: EngineSearchInfo,
        *,
        force: bool = False,
        root_fen: str | None = None,
        submitted_move: str | None = None,
    ) -> None:
        now = time.monotonic()
        throttle_key = str(engine.get_name()) if self._relay_engine_data.get(int(engine.get_name()), {}).get("role") else side
        if not force and now - self._last_engine_info_at.get(throttle_key, 0.0) < ENGINE_INFO_PUBLISH_INTERVAL_S:
            return
        self._last_engine_info_at[throttle_key] = now
        engine_data = _live_engine_data(info)
        engine_id = int(engine.get_name())
        engine_data["engine_id"] = engine_id
        engine_data.update(self._relay_engine_data.get(engine_id, {}))
        root_fen = root_fen or self._game.state.get_board().fen()
        engine_data["root_fen"] = root_fen
        if submitted_move is not None and engine_data.get("role"):
            engine_data.update({
                "submitted_move": submitted_move,
                "submission_id": f"{self._game_id}:{engine_id}:{root_fen}",
                "submitted_at": datetime.now(UTC).isoformat(),
            })
        variant = getattr(self._game.state.get_board(), "variant", "dfrc" if self._game.state.get_board().chess960 else "standard")
        engine_data["variant"] = variant
        engine_data["pv_san"] = pv_to_san(info.pv, root_fen, variant=variant) or "not recorded"
        engine_data["info"] = line
        publish_engine_info(
            self._tournament_id,
            {
                "tournament_id": self._tournament_id,
                "game_id": self._game_id,
                "engine_id": engine_id,
                "side": side,
                "raw": line,
                "root_fen": root_fen,
                "engine_data": engine_data,
            },
        )


def _live_clock_payload(
    game: Game,
    active_side: str,
    active_remaining_ms: int | None,
) -> dict[str, int | None]:
    white_ms = _clock_time_ms(game.white_tm)
    black_ms = _clock_time_ms(game.black_tm)
    if active_side == "white":
        white_ms = active_remaining_ms if white_ms is not None else None
    else:
        black_ms = active_remaining_ms if black_ms is not None else None
    return {
        "white": white_ms,
        "black": black_ms,
    }


def _clock_time_ms(clock) -> int | None:
    remaining_time = clock.get_remaining_time()
    if remaining_time is not None:
        return remaining_time
    return clock.get_remaining_move_time()


def _live_engine_data(info: EngineSearchInfo | None) -> dict[str, Any]:
    if info is None:
        return {
            "depth": "-",
            "seldepth": "-",
            "nps": "-",
            "nodes": "-",
            "hashfull": "-",
            "eval": "-",
            "pv": "not recorded",
        }

    nps = info.nps
    if nps is None and info.nodes is not None and info.time_ms > 0:
        nps = int(info.nodes / (info.time_ms / 1000))

    return {
        "depth": str(info.depth) if info.depth is not None else "-",
        "seldepth": str(info.seldepth) if info.seldepth is not None else "-",
        "nps": f"{nps:,}" if nps is not None else "-",
        "nodes": f"{info.nodes:,}" if info.nodes is not None else "-",
        "time_ms": info.time_ms,
        "hashfull": str(info.hashfull) if info.hashfull is not None else "-",
        "eval": _live_eval_label(info),
        "eval_cp": info.eval_cp,
        "eval_mate": info.eval_mate,
        "pv": info.pv or "not recorded",
    }


def _live_eval_label(info: EngineSearchInfo) -> str:
    prefix = {"lowerbound": "≥", "upperbound": "≤"}.get(info.score_bound, "")
    if info.eval_mate is not None:
        return f"{prefix}#{info.eval_mate}"
    if info.eval_cp is not None:
        return f"{prefix}{info.eval_cp / 100:+.2f}"
    return "-"


def _worker_assignment_payload(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
    game: GameRecord,
    assignment: GameAssignmentRecord,
    opening: OpeningPositionRecord | None,
    engines: dict[int, EngineSpec],
    required_resources: WorkerResources,
    benchmark_reference: GameBenchmarkReferenceRecord | None,
) -> WorkerGameAssignment:
    from cope.events.engine_relay import relay_assignment_for_game

    relay = relay_assignment_for_game(connection, game)
    return WorkerGameAssignment(
        variant=tournament.config.variant,
        rules_revision=tournament.config.rules_revision,
        assignment=GameAssignment(
            assignment_id=assignment.id,
            assignment_key=assignment.assignment_key,
            game_id=game.id,
            slots={
                ColorSlot.WHITE: game.white_engine_id,
                ColorSlot.BLACK: game.black_engine_id,
            },
            time_control=tournament.config.time_control,
            uci_options_overrides={
                engine_id: _tournament_engine_options(tournament, engine_id, relay)
                for engine_id in engines
            },
            engine_relay=relay,
        ),
        tournament_name=tournament.name,
        round=game.round,
        initial_fen=_starting_board(opening, variant=tournament.config.variant).fen(),
        opening_name=None if opening is None else opening.name,
        opening_moves=() if opening is None else opening.moves,
        max_plies=_assignment_max_plies(connection, tournament, opening),
        engines=engines,
        required_resources=required_resources,
        benchmark_reference=(
            None
            if benchmark_reference is None
            else GameBenchmarkReference(
                hardware_key=benchmark_reference.hardware_key,
                engine_nps=benchmark_reference.engine_nps,
            )
        ),
    )


def _assignment_engines(
    connection: sqlite3.Connection,
    game: GameRecord,
    *,
    preload_event_engines: bool = False,
) -> dict[int, EngineSpec]:
    from cope.events.engine_relay import (
        relay_engine_ids_for_game,
        relay_engine_ids_for_tournament,
    )
    from cope.events.puzzle_gauntlet import puzzle_gauntlet_engine_ids_for_tournament

    engines: dict[int, EngineSpec] = {}
    engine_ids = {
        game.white_engine_id,
        game.black_engine_id,
        *relay_engine_ids_for_game(connection, game),
    }
    if preload_event_engines:
        engine_ids.update(
            relay_engine_ids_for_tournament(connection, game.tournament_id)
        )
        engine_ids.update(
            puzzle_gauntlet_engine_ids_for_tournament(connection, game.tournament_id)
        )
    for engine_id in engine_ids:
        engine = get_engine(connection, engine_id, tournament_id=game.tournament_id)
        if engine is None:
            raise RuntimeError(f"unknown engine {engine_id}")
        engines[engine_id] = engine
    return engines


def _engine_options(
    assignment: WorkerGameAssignment,
    engine_id: int,
) -> dict[str, str | int | bool]:
    spec = assignment.engines.get(engine_id)
    if spec is None:
        raise RuntimeError(f"assignment missing engine {engine_id}")

    return _merge_uci_options(
        spec.uci_options,
        assignment.assignment.uci_options_overrides.get(engine_id, {}),
    )


def _tournament_required_resources(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
    *,
    engine_count: int = 2,
    participant_engine_ids: tuple[int, ...] | None = None,
) -> WorkerResources:
    from cope.events.engine_relay import relay_resources_for_tournament

    if tournament.config.variant == "secret-queen":
        return WorkerResources(
            threads=SEARCH_WORKERS,
            hash_mb=SEARCH_WORKERS * engine_count * (tournament.config.engine_hash_mb + ENGINE_PROCESS_MEMORY_OVERHEAD_MB),
        )
    relay_resources = relay_resources_for_tournament(
        connection,
        tournament.id,
        participant_engine_ids,
    )
    if relay_resources:
        return WorkerResources(
            threads=max(threads for threads, _ in relay_resources),
            hash_mb=sum(
                hash_mb + ENGINE_PROCESS_MEMORY_OVERHEAD_MB
                for _, hash_mb in relay_resources
            ),
        )
    return WorkerResources(
        threads=tournament.config.engine_threads,
        hash_mb=(
            tournament.config.engine_hash_mb + ENGINE_PROCESS_MEMORY_OVERHEAD_MB
        )
        * max(1, engine_count),
    )


def _event_preload_required_resources(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
    engines: dict[int, EngineSpec],
) -> WorkerResources:
    from cope.events.puzzle_gauntlet import puzzle_gauntlet_engine_ids_for_tournament

    gauntlet_engine_ids = puzzle_gauntlet_engine_ids_for_tournament(
        connection,
        tournament.id,
    )
    if gauntlet_engine_ids:
        engine_count = len(set(gauntlet_engine_ids))
        return WorkerResources(
            threads=tournament.config.engine_threads * engine_count,
            hash_mb=(
                tournament.config.engine_hash_mb + ENGINE_PROCESS_MEMORY_OVERHEAD_MB
            )
            * engine_count,
        )
    return _tournament_required_resources(
        connection,
        tournament,
        engine_count=len(engines),
    )


def _worker_available_resources(
    connection: sqlite3.Connection,
    worker: WorkerRecord,
    *,
    used_resources: tuple[int, int] | None = None,
) -> tuple[int, int, int] | None:
    capacity = worker.capacity
    if capacity is None:
        return None
    if used_resources is None:
        used_threads = 0
        used_hash_mb = 0
        rows = connection.execute(
            """
            SELECT tournaments.id, games.white_engine_id, games.black_engine_id
            FROM game_assignments
            JOIN games ON games.id = game_assignments.game_id
            JOIN tournaments ON tournaments.id = games.tournament_id
            WHERE game_assignments.worker_id = ?
              AND game_assignments.status IN ('assigned', 'acked', 'live')
              AND games.status IN ('assigned', 'live')
            """,
            (worker.id,),
        )
        for row in rows:
            active_tournament = get_tournament(connection, int(row["id"]))
            if active_tournament is None:
                continue
            resources = _tournament_required_resources(
                connection,
                active_tournament,
                participant_engine_ids=(
                    int(row["white_engine_id"]),
                    int(row["black_engine_id"]),
                ),
            )
            used_threads += resources.threads
            used_hash_mb += resources.hash_mb
    else:
        used_threads, used_hash_mb = used_resources
    thread_capacity = capacity.threads
    if used_threads and connection.execute(
        """SELECT 1 FROM game_assignments assignment
           JOIN games game ON game.id = assignment.game_id
           JOIN tournaments tournament ON tournament.id = game.tournament_id
           WHERE assignment.worker_id = ? AND assignment.status IN ('assigned', 'acked', 'live')
             AND tournament.config::jsonb ->> 'clock_reference_hardware_key' IS NOT NULL
           LIMIT 1""",
        (worker.id,),
    ).fetchone() is not None:
        thread_capacity = min(thread_capacity, worker.hw.physical_cores)
    return (
        max(0, thread_capacity - used_threads),
        max(0, capacity.hash_mb - used_hash_mb),
        max(0, min(capacity.threads, worker.hw.physical_cores) - used_threads),
    )


def _tournament_engine_options(
    tournament: TournamentRecord,
    engine_id: int,
    relay: EngineRelayAssignment | None = None,
) -> dict[str, str | int | bool]:
    options = dict(tournament.config.uci_options)
    options.update(get_variant(tournament.config.variant).uci_options())
    member = (
        next(
            (
                member
                for team in relay.teams.values()
                for member in team.members
                if member.engine_id == engine_id
            ),
            None,
        )
        if relay is not None
        else None
    )
    kibitzer = relay.kibitzer if relay is not None and relay.kibitzer is not None and relay.kibitzer.engine_id == engine_id else None
    options["Threads"] = (
        member.threads if member is not None else kibitzer.threads if kibitzer is not None else tournament.config.engine_threads
    )
    options["Hash"] = (
        member.hash_mb if member is not None else kibitzer.hash_mb if kibitzer is not None else tournament.config.engine_hash_mb
    )
    return options


def _merge_uci_options(
    base: dict[str, str | int | bool],
    overrides: dict[str, str | int | bool],
) -> dict[str, str | int | bool]:
    overridden_names = {name.strip().lower() for name in overrides}
    merged = {
        name: value
        for name, value in base.items()
        if name.strip().lower() not in overridden_names
    }
    merged.update(overrides)
    return merged


def _runtime_time_control(time_control: TimeControl) -> RuntimeTimeControl:
    if isinstance(time_control, IncrementTimeControl):
        return RuntimeTimeControl(
            TimeControlCategory.INCREMENT,
            initial_time=time_control.initial_ms,
            increment=time_control.increment_ms,
        )
    if isinstance(time_control, MoveTimeControl):
        return RuntimeTimeControl(
            TimeControlCategory.MOVETIME,
            move_time=time_control.move_time_ms,
        )
    if isinstance(time_control, MovesToGoTimeControl):
        return RuntimeTimeControl(
            TimeControlCategory.MOVESTOGO,
            initial_time=time_control.initial_ms,
            moves_to_go=time_control.moves_to_go,
        )
    if isinstance(time_control, MoveNodesTimeControl):
        return RuntimeTimeControl(
            TimeControlCategory.MOVENODES,
            nodes=time_control.nodes,
        )
    raise RuntimeError(f"unsupported time control: {time_control}")


def _validated_game(connection: sqlite3.Connection, game_id: int) -> GameRecord:
    game = get_game(connection, game_id)
    if game is None:
        raise RuntimeError(f"unknown game {game_id}")
    if game.status in TERMINAL_GAME_STATUSES:
        raise RuntimeError(f"game {game_id} is already {game.status}")
    return game


def _validated_assignment_record(
    connection: sqlite3.Connection,
    assignment: WorkerGameAssignment,
) -> GameAssignmentRecord:
    payload = assignment.assignment
    assignment_record = get_game_assignment(connection, payload.assignment_id)
    if assignment_record is None:
        raise RuntimeError(f"unknown assignment {payload.assignment_id}")
    if assignment_record.assignment_key != payload.assignment_key:
        raise RuntimeError(f"stale assignment {payload.assignment_id}")
    if assignment_record.game_id != payload.game_id:
        raise RuntimeError(f"assignment {payload.assignment_id} game mismatch")
    if assignment_record.status not in {"assigned", "acked", "live"}:
        raise RuntimeError(
            f"assignment {payload.assignment_id} is no longer active "
            f"({assignment_record.status})"
        )
    return assignment_record


def _validated_tournament(
    connection: sqlite3.Connection,
    tournament_id: int,
) -> TournamentRecord:
    tournament = get_tournament(connection, tournament_id)
    if tournament is None:
        raise RuntimeError(f"unknown tournament {tournament_id}")
    return tournament


def _next_playable_game_for_worker(
    connection: sqlite3.Connection,
    tournament_id: int,
    worker: WorkerRecord,
    *,
    excluded_engine_ids: frozenset[int] = frozenset(),
    excluded_game_ids: frozenset[int] = frozenset(),
) -> GameRecord | None:
    conditions = """
      tournament_id = ? AND status = 'pending'
      AND white_engine_id NOT IN (SELECT id FROM blocked_versions)
      AND black_engine_id NOT IN (SELECT id FROM blocked_versions)
    """
    parameters: list[int] = [worker.id, tournament_id]
    if excluded_engine_ids:
        blocked = tuple(sorted(excluded_engine_ids))
        placeholders = ", ".join("?" for _ in blocked)
        conditions += (
            f" AND white_engine_id NOT IN ({placeholders})"
            f" AND black_engine_id NOT IN ({placeholders})"
        )
        parameters.extend(blocked)
        parameters.extend(blocked)
    if excluded_game_ids:
        blocked_games = tuple(sorted(excluded_game_ids))
        placeholders = ", ".join("?" for _ in blocked_games)
        conditions += f" AND id NOT IN ({placeholders})"
        parameters.extend(blocked_games)
    local_version_ids = [
        int(row["id"])
        for row in connection.execute(
            """SELECT local_version.id
               FROM engine_versions local_version
               JOIN worker_engine_discoveries discovery
                 ON discovery.local_key = local_version.worker_local_key
               WHERE discovery.worker_id = ?
                 AND local_version.distribution = 'worker_local'""",
            (worker.id,),
        )
    ]
    for prefer_local in (True, False) if local_version_ids else (False,):
        selection_conditions = conditions
        selection_parameters = list(parameters)
        if prefer_local:
            selection_conditions += " AND (white_engine_id = ANY(?) OR black_engine_id = ANY(?))"
            selection_parameters.extend((local_version_ids, local_version_ids))
        row = connection.execute(
            f"""
        WITH blocked_versions AS MATERIALIZED (
          SELECT local_version.id
          FROM engine_versions local_version
          WHERE local_version.distribution = 'worker_local'
            AND NOT EXISTS (
              SELECT 1
              FROM worker_engine_discoveries discovery
              WHERE discovery.worker_id = ?
                AND discovery.local_key = local_version.worker_local_key
            )
        )
        SELECT id
        FROM games
        WHERE {selection_conditions}
        ORDER BY ((game_number - 1) / 2), round, pair_index, game_number, id
        LIMIT 1
            """,
            selection_parameters,
        ).fetchone()
        if row is not None:
            return get_game(connection, int(row["id"]))
    return None


def _worker_has_local_engines(
    connection: sqlite3.Connection,
    worker_id: int,
    engines: tuple[EngineSpec, ...],
) -> bool:
    required = {
        engine.worker_local_key
        for engine in engines
        if engine.distribution == "worker_local"
        and engine.worker_local_key is not None
    }
    if not required:
        return True
    placeholders = ", ".join("?" for _ in required)
    discovered = {
        str(row["local_key"])
        for row in connection.execute(
            f"""SELECT local_key FROM worker_engine_discoveries
                WHERE worker_id = ? AND local_key IN ({placeholders})""",
            (worker_id, *sorted(required)),
        )
    }
    return discovered == required


def _active_game_count(connection: sqlite3.Connection, tournament_id: int) -> int:
    row = connection.execute(
        """
        SELECT COUNT(*) AS count
        FROM games
        WHERE tournament_id = ? AND status IN ('assigned', 'live')
        """,
        (tournament_id,),
    ).fetchone()
    return 0 if row is None else int(row["count"])


def _paired_game_queue(games: tuple[GameRecord, ...]) -> tuple[GameRecord, ...]:
    groups: dict[
        tuple[int, int, int | None, int | None, int, str | None],
        list[GameRecord],
    ] = {}
    for game in games:
        engine1_id, engine2_id = sorted(
            (game.white_engine_id, game.black_engine_id)
        )
        key = (
            engine1_id,
            engine2_id,
            game.opening_id,
            game.match_id,
            (game.game_number - 1) // 2,
            game.tiebreak_kind,
        )
        groups.setdefault(key, []).append(game)
    paired_groups = sorted(
        groups.values(),
        key=lambda paired_games: min(
            (
                (game.game_number - 1) // 2,
                game.round,
                game.pair_index,
                game.id,
            )
            for game in paired_games
        ),
    )
    return tuple(
        game
        for paired_games in paired_groups
        for game in sorted(paired_games, key=lambda item: (item.game_number, item.id))
    )


def _finish_tournament_if_complete(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
) -> bool:
    from cope.events.engine_hand_brain import advance_hand_brain
    from cope.events.secret_queen_competition import advance_competition

    secret_queen = advance_competition(connection, tournament)
    if secret_queen is not None:
        return secret_queen.complete
    hand_brain = advance_hand_brain(connection, tournament)
    if hand_brain is not None:
        return hand_brain.complete
    if tournament.config.format in {"round_robin", "gauntlet"}:
        counts = connection.execute(
            """
            SELECT
              COUNT(*) AS total,
              COUNT(*) FILTER (
                WHERE status NOT IN ('finished', 'abandoned')
              ) AS unfinished
            FROM games
            WHERE tournament_id = ?
            """,
            (tournament.id,),
        ).fetchone()
        if (
            counts is None
            or int(counts["total"]) == 0
            or int(counts["unfinished"]) > 0
        ):
            return False
        from cope.events.puzzle_gauntlet import advance_puzzle_gauntlet

        gauntlet_result = advance_puzzle_gauntlet(connection, tournament.id)
        if gauntlet_result == "advanced":
            return False

    current = lock_tournament(connection, tournament.id)
    if current is None or current.status != "running":
        return False

    if current.config.format == "round_robin" and connection.execute(
        "SELECT 1 FROM games WHERE tournament_id = ? AND status IN ('pending', 'assigned', 'live') LIMIT 1",
        (current.id,),
    ).fetchone() is not None:
        return False

    games = list_games(connection, current.id)
    if not games:
        return False
    all_terminal = all(game.status in TERMINAL_GAME_STATUSES for game in games)
    if all_terminal and any(game.status == "abandoned" for game in games):
        set_tournament_status(connection, current.id, "aborted")
        return False

    if all_terminal:
        from cope.events.duck_vs_fish import advance_odds

        if advance_odds(connection, current.id):
            return False

    if current.config.format in {"round_robin", "gauntlet"}:
        if not all_terminal:
            return False
        set_tournament_status(connection, current.id, "finished")
        finished = get_tournament(connection, current.id) or current
        if any(game.record_eligible for game in games):
            announce_tournament_finished(connection, finished)
        return True

    advance = advance_tournament(connection, current)
    games = list_games(connection, current.id)
    if not advance.complete or any(game.status not in TERMINAL_GAME_STATUSES for game in games):
        return False

    set_tournament_status(connection, current.id, "finished")
    finished = get_tournament(connection, current.id) or current
    if any(game.record_eligible for game in games):
        announce_tournament_finished(connection, finished)
    return True


def _starting_board(opening: OpeningPositionRecord | None, *, variant: str = "standard") -> Position:
    return create_board(None if opening is None else opening.start_fen, variant=variant)


def _secret_queen_files(connection, game: GameRecord) -> tuple[int, int]:
    from secrets import randbelow

    key = (game.tournament_id, game.round, game.pair_index)
    saved = connection.execute(
        """
        SELECT existing.id, secret.black_file, secret.white_file
        FROM games existing
        JOIN secret_queen_game_secrets secret ON secret.game_id = existing.id
        WHERE existing.tournament_id = ? AND existing.round = ? AND existing.pair_index = ?
        ORDER BY (existing.id <> ?), existing.id
        LIMIT 1
        """,
        (*key, game.id),
    ).fetchone()
    if saved is not None and saved["id"] == game.id:
        return saved["black_file"], saved["white_file"]
    if saved is None:
        connection.execute(
            """
            INSERT INTO secret_queen_pairs (tournament_id, round, pair_index, black_file, white_file)
            VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING
            """,
            (*key, randbelow(8), randbelow(8)),
        )
        saved = connection.execute(
            "SELECT black_file, white_file FROM secret_queen_pairs WHERE tournament_id = ? AND round = ? AND pair_index = ?",
            key,
        ).fetchone()
    connection.execute(
        "INSERT INTO secret_queen_game_secrets (game_id, black_file, white_file) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
        (game.id, saved["black_file"], saved["white_file"]),
    )
    row = connection.execute(
        "SELECT black_file, white_file FROM secret_queen_game_secrets WHERE game_id = ?",
        (game.id,),
    ).fetchone()
    return row["black_file"], row["white_file"]


def _validate_new_game_attempt(
    recorded_moves: tuple[MoveRecord, ...],
    has_pause_checkpoint: bool,
) -> None:
    if recorded_moves and not has_pause_checkpoint:
        raise RuntimeError(
            "game assignment contains moves from an earlier attempt; "
            "interrupted games must be reset before reassignment"
        )


def _max_plies(tournament: TournamentRecord) -> int:
    max_moves = tournament.config.adjudication.max_moves
    if max_moves is not None:
        return max_moves * 2
    return MAX_LEGAL_GAME_PLIES


def _assignment_max_plies(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
    opening: OpeningPositionRecord | None,
) -> int:
    gauntlet = connection.execute(
        "SELECT 1 FROM puzzle_gauntlet_events WHERE tournament_id = ?",
        (tournament.id,),
    ).fetchone()
    if gauntlet is not None:
        return _starting_board(opening).ply() + 1
    return _max_plies(tournament)


def _adjudication_result(
    config: AdjudicationConfig,
    moves: Sequence[MoveRecord],
) -> tuple[str, str] | None:
    draw = config.draw
    if draw is not None:
        window = _adjudication_window(moves, draw.consecutive_plies)
        if window and all(
            (move.ply + 1) // 2 >= draw.min_fullmove
            and move.eval_mate is None
            and move.eval_cp is not None
            and move.score_bound is None
            and abs(move.eval_cp) <= draw.max_abs_cp
            for move in window
        ):
            return (
                "1/2-1/2",
                "draw adjudication: both engines agreed within "
                f"+/-{draw.max_abs_cp}cp for {draw.consecutive_plies} consecutive plies",
            )

    resign = config.resign
    if resign is None:
        return None
    window = _adjudication_window(moves, resign.consecutive_plies)
    if not window:
        return None

    winners: list[str] = []
    for move in window:
        score = _white_relative_move_score(move)
        if score is None:
            return None
        mate, cp, bound = score
        if mate is not None:
            if mate == 0 or bound is not None:
                return None
            winners.append("white" if mate > 0 else "black")
        elif cp is not None:
            winner = _decisive_score_winner(cp, bound, resign.min_abs_cp)
            if winner is None:
                return None
            winners.append(winner)
        else:
            return None

    winner = winners[0]
    if any(candidate != winner for candidate in winners[1:]):
        return None
    return (
        "1-0" if winner == "white" else "0-1",
        f"win adjudication: both engines agreed {winner} was winning for "
        f"{resign.consecutive_plies} consecutive plies",
    )


def _adjudication_window(
    moves: Sequence[MoveRecord],
    consecutive_plies: int,
) -> Sequence[MoveRecord]:
    if len(moves) < consecutive_plies:
        return ()
    window = moves[-consecutive_plies:]
    if any(current.ply != previous.ply + 1 for previous, current in zip(window, window[1:])):
        return ()
    if len({move.ply % 2 for move in window}) != 2:
        return ()
    return window


def _white_relative_move_score(
    move: MoveRecord,
) -> tuple[int | None, int | None, str | None] | None:
    mover_sign = 1 if move.ply % 2 == 1 else -1
    bound = move.score_bound
    if mover_sign < 0:
        bound = {"lowerbound": "upperbound", "upperbound": "lowerbound"}.get(bound)
    if move.eval_mate is not None:
        return mover_sign * move.eval_mate, None, bound
    if move.eval_cp is not None:
        return None, mover_sign * move.eval_cp, bound
    return None


def _decisive_score_winner(cp: int, bound: str | None, threshold: int) -> str | None:
    if cp >= threshold and bound != "upperbound":
        return "white"
    if cp <= -threshold and bound != "lowerbound":
        return "black"
    return None


def _max_moves_result(
    tournament: TournamentRecord,
    moves: Sequence[MoveRecord],
) -> tuple[str, str]:
    if get_variant(tournament.config.variant).duck or tournament.config.variant == "tak":
        return "1/2-1/2", "max moves"
    score = _latest_white_relative_score(moves)
    if score is None:
        return "1/2-1/2", "max moves"

    mate, cp, bound = score
    if mate is not None:
        if bound is not None:
            return "1/2-1/2", "max moves"
        if mate > 0:
            return "1-0", "max moves: white has forced mate"
        if mate < 0:
            return "0-1", "max moves: black has forced mate"
        return "1/2-1/2", "max moves"

    if cp is None:
        return "1/2-1/2", "max moves"

    threshold = _max_moves_decisive_cp(tournament)
    winner = _decisive_score_winner(cp, bound, threshold)
    if winner == "white":
        return "1-0", f"max moves: white winning by evaluation ({cp / 100:+.2f})"
    if winner == "black":
        return "0-1", f"max moves: black winning by evaluation ({cp / 100:+.2f})"
    if bound is not None:
        return "1/2-1/2", "max moves"
    return "1/2-1/2", f"max moves: evaluation within decisive threshold ({cp / 100:+.2f})"


def _latest_white_relative_score(
    moves: Sequence[MoveRecord],
) -> tuple[int | None, int | None, str | None] | None:
    for move in reversed(moves):
        score = _white_relative_move_score(move)
        if score is not None:
            return score
    return None


def _max_moves_decisive_cp(tournament: TournamentRecord) -> int:
    resign_rule = tournament.config.adjudication.resign
    if resign_rule is not None:
        return resign_rule.min_abs_cp
    return DEFAULT_MAX_MOVES_DECISIVE_CP


def _build_pgn(
    connection: sqlite3.Connection,
    tournament: TournamentRecord,
    game: GameRecord,
    opening: OpeningPositionRecord | None,
    moves: Sequence[MoveRecord],
    result: str,
    termination: str,
    calibration=None,
) -> str:
    white = get_engine(connection, game.white_engine_id, tournament_id=tournament.id if calibration is not None else None)
    black = get_engine(connection, game.black_engine_id, tournament_id=tournament.id if calibration is not None else None)
    extra_headers: dict[str, Any] = {}
    if calibration is not None:
        for side in ("white", "black"):
            initial = calibration[f"{side}_initial_ms"]
            increment = calibration[f"{side}_increment_ms"]
            extra_headers[f"{side.title()}TimeControlMs"] = f"{initial}+{increment}"
        extra_headers["ClockReferenceHardware"] = calibration["reference_hardware_key"]
        extra_headers["ClockWorkerHardware"] = calibration["worker_hardware_key"]
    white_name = (
        " ".join((white.name, white.version))
        if white is not None
        else f"Engine {game.white_engine_id}"
    )
    black_name = (
        " ".join((black.name, black.version))
        if black is not None
        else f"Engine {game.black_engine_id}"
    )
    from cope.events.engine_relay import relay_assignment_for_game

    relay = relay_assignment_for_game(connection, game)
    if relay is not None:
        white_team = relay.teams[ColorSlot.WHITE]
        black_team = relay.teams[ColorSlot.BLACK]
        white_name = white_team.name
        black_name = black_team.name
        extra_headers = {
            "EventType": "Hand & Brain" if relay.mode == "hand_brain" else "Engine Relay",
            "WhiteRelay": ", ".join(str(member.engine_id) for member in white_team.members),
            "BlackRelay": ", ".join(str(member.engine_id) for member in black_team.members),
        }
    render = render_ptn if tournament.config.variant == "tak" else render_annotated_pgn
    return render(
        PgnGame(
            id=game.id,
            tournament_id=tournament.id,
            event=tournament.name,
            round=game.round,
            game_number=game.game_number,
            white=white_name,
            black=black_name,
            result=result,
            termination=termination,
            opening=opening.name if opening is not None else None,
            start_fen=opening.start_fen if opening is not None else None,
            started_at=game.started_at,
            time_control=tournament.config.time_control.model_dump(mode="json"),
            moves=moves,
            extra_headers=extra_headers,
            variant=tournament.config.variant,
        )
    )
