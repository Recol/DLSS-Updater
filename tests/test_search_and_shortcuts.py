"""Typo-tolerant search, keyboard shortcuts and dialog-only handlers."""

from types import SimpleNamespace
from typing import Any

import flet as ft
import pytest

from dlss_updater.search_service import fuzzy_name_matches
from dlss_updater.ui_flet.components import dialogs
from dlss_updater.ui_flet.views.games_view import GamesView
from dlss_updater.ui_flet.views.main_view import MainView

NAMES = [
    "Cyberpunk 2077", "The Witcher 3: Wild Hunt", "Baldur's Gate 3", "Red Dead Redemption 2",
    "Marvel's Spider-Man Remastered", "Remnant II", "Satisfactory", "Call of Duty", "Alan Wake 2",
]


@pytest.mark.parametrize("query, expected", [
    ("cyberpnk", "Cyberpunk 2077"),
    ("witcher3", "The Witcher 3: Wild Hunt"),
    ("baldurs gate", "Baldur's Gate 3"),
    ("spiderman", "Marvel's Spider-Man Remastered"),
    ("alan wke", "Alan Wake 2"),
    ("remnant 2", "Remnant II"),
])
def test_misspelt_names_are_found(query, expected):
    assert [NAMES[i] for i in fuzzy_name_matches(query, NAMES)] == [expected]


@pytest.mark.parametrize("query", ["", "x", "!!", "fifa", "halo", "minecraft", "elden ring", "asdfgh"])
def test_unrelated_queries_match_nothing(query):
    assert fuzzy_name_matches(query, NAMES) == []


def _view(query):
    cards = {
        i: SimpleNamespace(
            game=SimpleNamespace(id=i, name=n, display_name=n, launcher="Steam"),
            is_ignored=False, has_backups=False, visible=True, _check_for_updates=lambda: False,
        )
        for i, n in enumerate(NAMES)
    }
    view: Any = SimpleNamespace(
        game_cards=cards, search_query=query, _show_ignored_games=True,
        _filter_needs_update=False, _filter_up_to_date=False, _filter_has_backups=False,
        _fuzzy_card_ids=set(), no_matches=SimpleNamespace(visible=False),
        no_matches_text=SimpleNamespace(value=""), _get_current_launcher=lambda: "Steam",
        _name_contains=GamesView._name_contains,
    )
    for name in ("_card_passes_filters", "_find_fuzzy_cards", "_sync_no_matches"):
        setattr(view, name, getattr(GamesView, name).__get__(view))
    count = GamesView._apply_visibility(view)
    shown = [c.game.name for c in cards.values() if c.visible]
    assert count == len(shown)
    return view, shown


def test_look_alikes_only_appear_when_nothing_matches_as_typed():
    assert _view("dead")[1] == ["Red Dead Redemption 2"]
    assert _view("wicher")[1] == ["The Witcher 3: Wild Hunt"]


def test_no_matches_message():
    view, shown = _view("fifa")
    assert shown == [] and view.no_matches.visible and "fifa" in view.no_matches_text.value
    view, shown = _view("")
    assert len(shown) == len(NAMES) and not view.no_matches.visible


def _press(key, *, ctrl=False, busy=False, open_dialogs=()):
    ran, fell_through = [], []
    view: Any = SimpleNamespace(
        _bulk_run_active=busy, run_scan="scan", _open_game_search="search",
        _page_ref=SimpleNamespace(
            run_task=ran.append, _dialogs=SimpleNamespace(controls=list(open_dialogs))
        ),
        navigation_controller=SimpleNamespace(handle_keyboard=fell_through.append),
    )
    view._is_dialog_open = MainView._is_dialog_open.__get__(view)
    event: Any = SimpleNamespace(key=key, ctrl=ctrl, alt=False)
    MainView._on_keyboard_event(view, event)
    return ran, bool(fell_through)


def test_shortcuts():
    assert _press("F5") == (["scan"], False)
    assert _press("F", ctrl=True) == (["search"], False)
    assert _press("F") == ([], True)
    assert _press("Escape") == ([], True)
    assert _press("F5", busy=True) == ([], False)
    assert _press("F5", open_dialogs=[ft.AlertDialog(open=True)]) == ([], False)
    assert _press("F5", open_dialogs=[ft.SnackBar("hi", open=True)]) == (["scan"], False)


def test_key_presses_and_closing_a_dialog_skip_the_page_update(monkeypatch):
    disabled = []
    monkeypatch.setattr(type(ft.context), "disable_auto_update", lambda self: disabled.append(1))
    _press("A")
    assert disabled == [1]
    popped = []
    page: Any = SimpleNamespace(pop_dialog=lambda: popped.append(1))
    dialogs.close_dialog(page)
    assert disabled == [1, 1] and popped == [1]
