import json
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from threading import RLock
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from fastapi import HTTPException


ORIGIN = "https://cope-chess.live"
_cache = {}
_lock = RLock()
_fetch_locks = [RLock() for _ in range(32)]


def read(path, ttl=5):
    lock = _fetch_locks[hash(path) % len(_fetch_locks)]
    with lock:
        cached = _cache.get(path)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        try:
            request = Request(ORIGIN + path, headers={"Accept": "application/json", "User-Agent": "Cope-DEV-TV/1"})
            with urlopen(request, timeout=20) as response:
                value = json.load(response)
        except HTTPError as error:
            raise HTTPException(404 if error.code == 404 else 502, "Production game unavailable") from error
        except (URLError, TimeoutError, ValueError) as error:
            raise HTTPException(502, "Production feed unavailable") from error
        with _lock:
            if len(_cache) >= 256:
                oldest = min(_cache, key=lambda key: _cache[key][0])
                _cache.pop(oldest, None)
            _cache[path] = (time.monotonic() + ttl, value)
        return value


def catalog():
    urls = read("/api/public-urls", 60)
    engines = read("/api/engines", 60)["engines"]
    families = {}
    for engine in engines:
        path = urls["engines"].get(str(engine["id"]))
        if path:
            families[path.rsplit("/", 1)[-1]] = {
                "name": engine["name"], "ids": {int(version["id"]) for version in engine["versions"]},
            }
    return families


def family(slug):
    value = catalog().get(slug)
    if value is None:
        raise HTTPException(404, "Engine not found on production")
    return value


def detail(tournament_id, **query):
    return read(f"/api/tournaments/{int(tournament_id)}?" + urlencode({"page_size": 25, **query}))


def snapshots(ids=None):
    tournaments = read("/api/tournaments?status=active")["tournaments"]
    selected = [item["record"] for item in tournaments if item["summary"].get("live", 0)
                and (ids is None or ids.intersection(item["record"]["config"]["participants"]))]
    with ThreadPoolExecutor(max_workers=4) as executor:
        return list(executor.map(lambda tournament: detail(tournament["id"], cross_table="true"), selected))


def directory():
    families = catalog()
    versions = {id: slug for slug, family in families.items() for id in family["ids"]}
    counts = defaultdict(int)
    for snapshot in snapshots():
        for game in snapshot["active_games"]:
            if game["status"] == "live":
                for slug in {versions.get(game["white_engine_id"]), versions.get(game["black_engine_id"])} - {None}:
                    counts[slug] += 1
    return {"source": "production", "engines": sorted([
        {"slug": slug, "name": families[slug]["name"], "live": count}
        for slug, count in counts.items()
    ], key=lambda value: (-value["live"], value["name"]))}


def channel(slug, tournament_id=None):
    engine = family(slug)
    ids = engine["ids"]
    items = snapshots(ids)
    if tournament_id and not any(item["tournament"]["id"] == tournament_id for item in items):
        previous = detail(tournament_id, cross_table="true")
        if ids.intersection(previous["tournament"]["config"]["participants"]):
            items.append(previous)
    games, tournaments, scores, recent = [], [], [], []
    for item in items:
        tournament = item["tournament"]
        config = tournament["config"]
        tournaments.append({"id": tournament["id"], "name": tournament["name"],
                            "variant": config["variant"], "time_control": config["time_control"]})
        games.extend(game for game in item["cross_table_games"] if game["status"] == "live"
                     and {game["white_engine_id"], game["black_engine_id"]} & ids)
        recent.extend(game for game in item["games"] if {game["white_engine_id"], game["black_engine_id"]} & ids)
        for standing in item["standings"]:
            if standing["engine_id"] not in ids:
                continue
            for opponent, score in standing.get("head_to_head", {}).items():
                for result, key in (("win", "wins"), ("draw", "draws"), ("loss", "losses")):
                    scores.append({"opponent": item["engines"].get(str(opponent), "—"),
                                   "side": None, "result": result, "count": score[key]})
    return {"source": "production", "name": engine["name"], "engine_ids": sorted(ids),
            "games": sorted(games, key=lambda game: (game.get("started_at") or "", game["id"])),
            "tournaments": tournaments, "scores": scores,
            "recent": sorted(recent, key=lambda game: game["id"], reverse=True)[:12]}


def playback(slug, game_id, tournament_id):
    if tournament_id is None:
        raise HTTPException(400, "Tournament required")
    engine = family(slug)
    item = detail(tournament_id, game_id=game_id)
    game = item["viewer_game"]
    if not game or not {game["white_engine_id"], game["black_engine_id"]} & engine["ids"]:
        raise HTTPException(404, "Game not found")
    number = game["game_number"] + (1 if game["game_number"] % 2 else -1)

    def paired(candidate):
        return (candidate and candidate["id"] != game_id
                and all(candidate.get(key) == game.get(key) for key in ("tournament_id", "round", "pair_index", "opening_id"))
                and candidate["white_engine_id"] == game["black_engine_id"]
                and candidate["black_engine_id"] == game["white_engine_id"]
                and candidate["game_number"] == number)

    pair = next((candidate for candidate in item["active_games"] + item["games"] if paired(candidate)), None)
    if pair is None:
        adjacent = game_id + (1 if game["game_number"] % 2 else -1)
        try:
            candidate = detail(tournament_id, game_id=adjacent)["viewer_game"]
            if paired(candidate):
                pair = candidate
        except HTTPException as error:
            if error.status_code != 404:
                raise
    config = item["tournament"]["config"]
    return {"source": "production", "game": game, "opening": item["opening"], "moves": item["viewer_moves"],
            "variant": config["variant"], "tournament": item["tournament"]["name"],
            "time_control": config["time_control"], "pair_id": pair["id"] if pair else None}
