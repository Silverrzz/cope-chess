from collections import defaultdict
import os

from fastapi import Depends, HTTPException, Request

from cope.adapters.http.responses import _json
from cope.db import get_game, get_tournament, list_active_games, list_moves
from cope.web.public_urls import public_url_catalog


def register_tv_routes(app, web):
    from cope.web import tv_source

    production = os.environ.get("COPE_TV_SOURCE") == "production"
    def catalog(connection):
        urls = public_url_catalog(connection)
        versions = {
            row["id"]: dict(row)
            for row in connection.execute(
                "SELECT v.id, v.engine_id, v.version, e.name FROM engine_versions v "
                "JOIN engines e ON e.id = v.engine_id WHERE NOT v.public_hidden"
            )
        }
        families = {
            path.rsplit("/", 1)[-1]: int(family)
            for family, path in urls["engines"].items()
        }
        return versions, families

    def active(connection, versions):
        excluded = web._event_linked_tournament_ids(connection)
        public = {row["id"] for row in connection.execute("SELECT id FROM tournaments WHERE status <> 'draft'")}
        return tuple(
            game for game in list_active_games(connection)
            if game.status == "live" and game.tournament_id not in excluded
            and game.white_engine_id in versions and game.black_engine_id in versions
            and game.tournament_id in public
        )

    def family(connection, slug):
        versions, families = catalog(connection)
        family_id = families.get(slug)
        if family_id is None:
            raise HTTPException(404, "Engine not found")
        ids = {id for id, value in versions.items() if value["engine_id"] == family_id}
        return versions, ids

    @app.get("/api/tv")
    def directory(connection=Depends(web._database)):
        if production:
            return _json(tv_source.directory())
        versions, families = catalog(connection)
        counts = defaultdict(int)
        for game in active(connection, versions):
            for id in {versions[game.white_engine_id]["engine_id"], versions[game.black_engine_id]["engine_id"]}:
                counts[id] += 1
        names = {value["engine_id"]: value["name"] for value in versions.values()}
        return _json({"engines": sorted([
            {"slug": slug, "name": names[id], "live": counts[id]}
            for slug, id in families.items() if counts[id]
        ], key=lambda value: (-value["live"], value["name"]))})

    @app.get("/api/tv/{slug}")
    def channel(slug: str, request: Request, tournament_id: int | None = None, connection=Depends(web._database)):
        if production:
            return _json(tv_source.channel(slug, tournament_id))
        versions, ids = family(connection, slug)
        names = web._engine_names(connection)
        games = [game for game in active(connection, versions)
                 if game.white_engine_id in ids or game.black_engine_id in ids]
        grouped = defaultdict(list)
        for game in games:
            grouped[game.tournament_id].append(game)
        if tournament_id is not None and tournament_id not in grouped:
            previous = get_tournament(connection, tournament_id)
            if (previous and previous.status != "draft" and not web._is_event_tournament(connection, tournament_id)
                    and set(previous.config.participants) & ids):
                grouped[tournament_id] = []
        boards = []
        tournaments = []
        scores = []
        recent = []
        for tournament_id, items in grouped.items():
            tournament = get_tournament(connection, tournament_id)
            tournaments.append({"id": tournament_id, "name": tournament.name,
                                "variant": tournament.config.variant,
                                "time_control": tournament.config.time_control})
            for board in web._cross_table_games_payload(
                connection, tuple(items), names, request.app.state.stream_hub.tournament_live(tournament_id)
            ):
                board["variant"] = tournament.config.variant
                boards.append(board)
            rows = connection.execute(
                "SELECT white_engine_id, black_engine_id, result, COUNT(*) AS games "
                "FROM games WHERE tournament_id = ? AND status = 'finished' AND record_eligible = 1 "
                "GROUP BY white_engine_id, black_engine_id, result", (tournament_id,)
            )
            for row in rows:
                for side, other in (("white", "black"), ("black", "white")):
                    if row[f"{side}_engine_id"] not in ids:
                        continue
                    result = row["result"]
                    if result not in {"1-0", "0-1", "1/2-1/2"}:
                        continue
                    scores.append({"opponent": names.get(row[f"{other}_engine_id"], "—"),
                                   "side": side, "result": "draw" if result == "1/2-1/2" else
                                   "win" if result == ("1-0" if side == "white" else "0-1") else "loss",
                                   "count": row["games"]})
            placeholders = ",".join("?" for _ in ids)
            rows = connection.execute(
                f"SELECT id FROM games WHERE tournament_id = ? AND record_eligible = 1 "
                f"AND status = 'finished' AND (white_engine_id IN ({placeholders}) "
                f"OR black_engine_id IN ({placeholders})) ORDER BY finished_at DESC, id DESC LIMIT 12",
                (tournament_id, *sorted(ids), *sorted(ids)),
            )
            recent.extend(web._game_payload(get_game(connection, row["id"]), names, live=True) for row in rows)
        return _json({"name": versions[next(iter(ids))]["name"], "engine_ids": sorted(ids),
                      "games": sorted(boards, key=lambda game: (game.get("started_at") or "", game["id"])),
                      "tournaments": tournaments, "scores": scores,
                      "recent": sorted(recent, key=lambda game: game["id"], reverse=True)[:12]})

    @app.get("/api/tv/{slug}/games/{game_id}")
    def playback(slug: str, game_id: int, tournament_id: int | None = None, connection=Depends(web._database)):
        if production:
            return _json(tv_source.playback(slug, game_id, tournament_id))
        versions, ids = family(connection, slug)
        game = get_game(connection, game_id)
        if game is None or not ({game.white_engine_id, game.black_engine_id} & ids):
            raise HTTPException(404, "Game not found")
        tournament = get_tournament(connection, game.tournament_id)
        if (tournament.status == "draft" or web._is_event_tournament(connection, tournament.id)
                or game.white_engine_id not in versions or game.black_engine_id not in versions
                or not game.record_eligible):
            raise HTTPException(404, "Game not found")
        names = web._engine_names(connection)
        opening = web._opening_view(connection, game.opening_id)
        moves = list_moves(connection, game.id)
        pair = connection.execute(
            "SELECT id FROM games WHERE tournament_id = ? AND round = ? AND pair_index = ? "
            "AND white_engine_id = ? AND black_engine_id = ? AND game_number = ? "
            "AND opening_id IS NOT DISTINCT FROM ? AND match_id IS NOT DISTINCT FROM ? "
            "AND record_eligible = 1 AND id <> ? LIMIT 1",
            (game.tournament_id, game.round, game.pair_index, game.black_engine_id, game.white_engine_id,
             game.game_number + (1 if game.game_number % 2 else -1), game.opening_id, game.match_id, game.id),
        ).fetchone()
        return _json({"game": web._game_payload(game, names, live=True), "opening": opening,
                      "moves": web._move_payloads(moves, opening, variant=tournament.config.variant),
                      "variant": tournament.config.variant, "tournament": tournament.name,
                      "time_control": tournament.config.time_control, "pair_id": pair["id"] if pair else None})
