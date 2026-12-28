"""Shared dialog helper."""

import flet as ft


def close_dialog(page: ft.Page) -> None:
    """Close the top dialog without redrawing the page behind it.

    For buttons that do nothing else. Since Flet 1.2, ``pop_dialog()`` no longer
    suppresses the handler's auto-update, and a no-change page update costs
    ~270 ms with 200 game cards. ``pop_dialog()`` sends the dialog's own change.
    """
    ft.context.disable_auto_update()
    page.pop_dialog()
