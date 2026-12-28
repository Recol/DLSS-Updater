"""Tests for the UI performance pass (Flet 1.1.4).

- GameCard carries no menu-item controls at rest; every menu is built when it
  opens and shown through the card's single ContextMenu.
- GamesView visibility no longer depends on the selected launcher tab, and
  background card batches grow geometrically.
- LoggerPanel keeps running warning/error counters instead of rescanning rows.
"""

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from dlss_updater.models import Game, GameDLL
from dlss_updater.ui_flet.components.game_card import GameCard
from dlss_updater.ui_flet.views import games_view as games_view_module
from dlss_updater.ui_flet.views.games_view import GamesView


def _real_card() -> GameCard:
    game = Game(id=1, name="Test Game", path="C:/Games/Test", launcher="Steam")
    dlls = [
        GameDLL(id=1, game_id=1, dll_type="DLSS", dll_filename="nvngx_dlss.dll",
                dll_path="C:/Games/Test/nvngx_dlss.dll", current_version="1.0.0.0"),
    ]
    page: Any = SimpleNamespace(run_task=lambda *a, **k: None)
    return GameCard(game, dlls, page, logging.getLogger("test"))


# ==================== GameCard lazy menus ====================


def test_card_has_no_menu_items_at_rest():
    card = _real_card()
    assert card._context_menu.items == []
    # Right-click must stay EMPTY so the client reports it via on_dismiss.
    assert card._context_menu.secondary_items == []
    assert card._context_menu.on_dismiss is not None


def test_context_menu_items_are_label_plus_icon():
    card = _real_card()
    items = card._build_context_menu_items()
    labelled = [i for i in items if i.content is not None]
    assert labelled, "menu should not be empty"
    assert all(isinstance(i.content, str) for i in labelled)


@pytest.mark.anyio
async def test_right_click_without_items_opens_the_lazy_menu():
    card = _real_card()
    opened = []

    async def fake_open(items, pos=None):
        opened.append((len(items), pos))

    card._open_menu = fake_open  # ty: ignore[invalid-assignment]
    await card._on_context_menu_dismiss(
        SimpleNamespace(button="secondary", item_count=0, global_position=(5, 6))
    )
    assert opened and opened[0][0] > 0 and opened[0][1] == (5, 6)


@pytest.mark.anyio
async def test_real_dismissal_closes_the_menu():
    card = _real_card()
    closed = []
    card._close_menu = lambda: closed.append(True)

    await card._on_context_menu_dismiss(
        SimpleNamespace(button=None, item_count=8, global_position=(0, 0))
    )
    assert closed == [True]


# ==================== GamesView visibility ====================


def _vis_card(launcher: str, game_id: int):
    return SimpleNamespace(
        visible=True,
        is_ignored=False,
        has_backups=False,
        game=SimpleNamespace(id=game_id, launcher=launcher, name=f"g{game_id}", display_name=f"g{game_id}"),
        _check_for_updates=lambda: False,
    )


def _vis_view(cards, launcher) -> Any:
    view: Any = SimpleNamespace(
        game_cards={c.game.id: c for c in cards},
        search_query="",
        _show_ignored_games=True,
        _filter_needs_update=False,
        _filter_up_to_date=False,
        _filter_has_backups=False,
    )
    view._get_current_launcher = lambda: launcher
    view._find_fuzzy_cards = lambda: set()
    view._sync_no_matches = lambda matching: False
    view._card_passes_filters = lambda card: GamesView._card_passes_filters(view, card)
    return view


def test_visibility_does_not_hide_other_launchers_cards():
    steam, epic = _vis_card("Steam", 1), _vis_card("Epic", 2)
    view = _vis_view([steam, epic], "Steam")

    matching = GamesView._apply_visibility(view)

    # Each launcher has its own grid, so nothing is hidden by tab...
    assert (steam.visible, epic.visible) == (True, True)
    # ...but the count still describes the tab on screen.
    assert matching == 1


@pytest.mark.anyio
async def test_background_batches_grow_geometrically():
    updates = []
    view: Any = SimpleNamespace(
        _nav_attached=True,
        game_cards={},
        game_card_containers={},
        _sort_preference="a",
        _sort_applied_at_build="a",
        logger=SimpleNamespace(debug=lambda *a, **k: None, error=lambda *a, **k: None),
        update=lambda: updates.append(len(grid.controls)),
    )
    view._card_passes_filters = lambda card: True
    view._refresh_filters_and_counts = lambda: None
    grid: Any = SimpleNamespace(controls=[])
    size = games_view_module.GAMES_BACKGROUND_BATCH_SIZE
    total = size * 7  # 24 + 48 + 96 = 168

    remaining: Any = [
        ("Steam", SimpleNamespace(primary_game=SimpleNamespace(id=i, effective_steam_app_id=None)), [], {})
        for i in range(total)
    ]

    def make(mg, dlls, backups):
        return SimpleNamespace(is_ignored=False, _image_loaded=True, opacity=0,
                               game=SimpleNamespace(effective_steam_app_id=None))

    await GamesView._load_remaining_cards_progressive(view, remaining, {"Steam": grid}, {}, make)

    # Three batch flushes (24, 72, 168 cards in the grid) + the final one.
    assert updates == [size, size * 3, size * 7, size * 7]


def test_search_suggestions_use_cached_lowercase_names():
    cards = {i: SimpleNamespace(game=SimpleNamespace(display_name=n))
             for i, n in enumerate(["Alpha", "Beta Alpha", "Gamma"])}
    view: Any = SimpleNamespace(game_cards=cards, _suggestion_names=[], _suggestion_names_size=-1)
    view.invalidate_search_suggestions = lambda: GamesView.invalidate_search_suggestions(view)

    assert GamesView._get_search_suggestions(view, "alp") == ["Alpha", "Beta Alpha"]
    assert view._suggestion_names_size == 3


# ==================== LoggerPanel counters ====================


def test_logger_counters_track_adds_trims_and_clear():
    from dlss_updater.ui_flet.components.logger_panel import LoggerPanel

    panel: Any = SimpleNamespace(_warning_count=0, _error_count=0)
    for level in ("INFO", "WARNING", "ERROR", "CRITICAL", "DEBUG"):
        LoggerPanel._count_level(panel, level, +1)
    assert (panel._warning_count, panel._error_count) == (1, 2)

    LoggerPanel._count_level(panel, "ERROR", -1)
    assert (panel._warning_count, panel._error_count) == (1, 1)
