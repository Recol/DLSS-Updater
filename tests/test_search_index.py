"""GameSearchIndex / fuzzy tier behaviour after the precomputed-index rewrite."""

from datetime import datetime

import anyio

from dlss_updater.models import Game
from dlss_updater.search_service import GameSearchIndex, GameSearchService


def _game(game_id: int, name: str, launcher: str = "Steam") -> Game:
    now = datetime.now()
    return Game(
        id=game_id, name=name, path=f"C:/{launcher}/{game_id}", launcher=launcher,
        last_scanned=now, created_at=now,
    )


GAMES = {
    "Steam": [
        _game(1, "Cyberpunk 2077"),
        _game(2, "The Witcher 3: Wild Hunt"),
        _game(3, "Half-Life 2"),
    ],
    "Epic": [
        _game(4, "Cyberpunk 2077", "Epic"),
        _game(5, "Alan Wake 2", "Epic"),
    ],
}


def _search(index, query, launcher=None):
    return [(r.game.id, r.match_type) for r in index.search(query, launcher)]


def test_tiers_and_ranking():
    index = GameSearchIndex()
    index.build(GAMES)

    assert _search(index, "cyberpunk 2077")[0][1] == "exact"
    assert {gid for gid, _ in _search(index, "cyber")} == {1, 4}
    assert all(t == "prefix" for _, t in _search(index, "cyber"))
    assert _search(index, "witcher") == [(2, "word")]
    assert _search(index, "life") == [(3, "word")]
    assert _search(index, "ild hun") == [(2, "substring")]
    assert _search(index, "wild witcher") == [(2, "multi_word")]


def test_launcher_filter():
    index = GameSearchIndex()
    index.build(GAMES)

    assert _search(index, "cyberpunk 2077", "Epic") == [(4, "exact")]
    assert _search(index, "witcher", "Epic") == []
    assert [g.id for g in index.get_all_games("Epic")] == [4, 5]


def test_rebuild_and_clear():
    index = GameSearchIndex()
    index.build(GAMES)
    index.build({"Steam": [_game(9, "Portal")]})

    assert _search(index, "cyber") == []
    assert _search(index, "portal") == [(9, "exact")]

    index.clear()
    assert not index.is_built()
    assert index.search("portal") == []


def test_fuzzy_keeps_same_named_games_and_ignores_case():
    service = GameSearchService()
    anyio.run(service.build_index, GAMES)
    try:
        results = anyio.run(service._fuzzy_search, "CYBERPUNK", None, 10, 60)
    finally:
        service.clear_index()

    ids = {r.game.id for r in results}
    # Both "Cyberpunk 2077" entries survive (a name-keyed dict collapsed them).
    assert {1, 4} <= ids
    assert all(r.match_type == "fuzzy" and r.score <= 50 for r in results)
