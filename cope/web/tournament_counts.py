from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from dataclasses import dataclass
from threading import Lock

from cope.db import TournamentRecord, connect_database


LOG = logging.getLogger(__name__)
ACTIVE_REFRESH_SECONDS = 5
ARCHIVE_REFRESH_SECONDS = 120
ARCHIVE_BATCH_GAMES = 40_000
ARCHIVE_BATCH_TOURNAMENTS = 32
EMPTY_COUNTS = dict.fromkeys(
    ("total", "pairs", "pending", "assigned", "live", "finished", "abandoned"), 0
)


@dataclass(frozen=True, slots=True)
class _Counts:
    status: str
    updated_at: float
    values: dict[str, int]


class TournamentCountsCache:
    def __init__(self) -> None:
        self._entries: dict[int, _Counts] = {}
        self._lock = Lock()
        self._duration_lock = Lock()
        self._durations: dict[int, tuple[float, int, int, float | None]] = {}

    def peek(self, tournament_id: int) -> dict[str, int] | None:
        entry = self._entries.get(tournament_id)
        return entry.values.copy() if entry is not None else None

    def get(
        self,
        connection: sqlite3.Connection,
        tournaments: tuple[TournamentRecord, ...],
    ) -> dict[int, dict[str, int]]:
        entries = self._entries
        if any(tournament.id not in entries for tournament in tournaments):
            with self._lock:
                missing = {
                    tournament.id: tournament.status
                    for tournament in tournaments
                    if tournament.id not in self._entries
                }
                self._load(connection, missing)
                entries = self._entries
        return {tournament.id: entries[tournament.id].values.copy() for tournament in tournaments}

    def completed_durations(
        self, connection: sqlite3.Connection, tournament_id: int, finished: int
    ) -> tuple[int, float | None]:
        if not finished:
            return 0, None
        with self._duration_lock:
            cached = self._durations.get(tournament_id)
            if cached is not None:
                updated_at, last_finished, sample, median = cached
                if last_finished == finished and time.monotonic() - updated_at < ARCHIVE_REFRESH_SECONDS:
                    return sample, median
            row = connection.execute(
                """
                SELECT COUNT(*) AS sample,
                       percentile_cont(0.5) WITHIN GROUP (
                           ORDER BY EXTRACT(EPOCH FROM duration)
                       ) AS median
                FROM (
                    SELECT finished_at::timestamptz - started_at::timestamptz AS duration
                    FROM tournament_games
                    WHERE tournament_id = ? AND record_eligible = 1 AND status = 'finished'
                      AND started_at IS NOT NULL AND finished_at IS NOT NULL
                ) durations
                WHERE duration > INTERVAL '0 seconds' AND duration <= INTERVAL '7 days'
                """,
                (tournament_id,),
            ).fetchone()
            sample = int(row["sample"])
            median = float(row["median"]) if row["median"] is not None else None
            self._durations[tournament_id] = time.monotonic(), finished, sample, median
            return sample, median

    async def run(self, database_url: str) -> None:
        while True:
            try:
                await asyncio.to_thread(self.refresh, database_url)
            except Exception:
                LOG.exception("tournament count refresh failed")
            await asyncio.sleep(ACTIVE_REFRESH_SECONDS)

    def refresh(self, database_url: str) -> None:
        connection = connect_database(database_url)
        try:
            statuses = {
                int(row["id"]): row["status"]
                for row in connection.execute("SELECT id, status FROM tournaments")
            }
            with self._lock:
                now = time.monotonic()
                active: dict[int, str] = {}
                archive: dict[int, str] = {}
                for tournament_id, status in statuses.items():
                    entry = self._entries.get(tournament_id)
                    archived = status in {"finished", "aborted"}
                    interval = ARCHIVE_REFRESH_SECONDS if archived else ACTIVE_REFRESH_SECONDS
                    if entry is None or entry.status != status or now - entry.updated_at >= interval:
                        due = archive if archived else active
                        due[tournament_id] = status
                self._load(connection, active)
                batch: dict[int, str] = {}
                games = 0
                for tournament_id in sorted(
                    archive,
                    key=lambda tournament_id: (
                        self._entries[tournament_id].updated_at
                        if tournament_id in self._entries else 0
                    ),
                ):
                    batch[tournament_id] = archive[tournament_id]
                    entry = self._entries.get(tournament_id)
                    games += entry.values["total"] if entry is not None else 2_000
                    if games >= ARCHIVE_BATCH_GAMES or len(batch) >= ARCHIVE_BATCH_TOURNAMENTS:
                        break
                self._load(connection, batch)
                self._entries = {
                    tournament_id: entry for tournament_id, entry in self._entries.items()
                    if tournament_id in statuses
                }
        finally:
            connection.close()

    def _load(self, connection: sqlite3.Connection, statuses: dict[int, str]) -> None:
        if not statuses:
            return
        counts = {tournament_id: EMPTY_COUNTS.copy() for tournament_id in statuses}
        for row in connection.execute(
            """
            SELECT tournament_id, COUNT(*) AS pairs, SUM(total) AS total,
                   SUM(pending) AS pending, SUM(assigned) AS assigned, SUM(live) AS live,
                   SUM(finished) AS finished, SUM(abandoned) AS abandoned
            FROM (
                SELECT tournament_id, COUNT(*) AS total,
                       COUNT(*) FILTER (WHERE status = 'pending') AS pending,
                       COUNT(*) FILTER (WHERE status = 'assigned') AS assigned,
                       COUNT(*) FILTER (WHERE status = 'live') AS live,
                       COUNT(*) FILTER (WHERE status = 'finished') AS finished,
                       COUNT(*) FILTER (WHERE status = 'abandoned') AS abandoned
                FROM tournament_games
                WHERE tournament_id = ANY(?) AND record_eligible = 1
                GROUP BY tournament_id, LEAST(white_engine_id, black_engine_id),
                         GREATEST(white_engine_id, black_engine_id), opening_id, match_id,
                         (game_number - 1) / 2, tiebreak_kind, source_tournament_id
            ) game_pairs
            GROUP BY tournament_id
            """,
            (list(statuses),),
        ):
            counts[int(row["tournament_id"])] = {key: int(row[key]) for key in EMPTY_COUNTS}
        now = time.monotonic()
        self._entries = {
            **self._entries,
            **{
                tournament_id: _Counts(statuses[tournament_id], now, values)
                for tournament_id, values in counts.items()
            },
        }
