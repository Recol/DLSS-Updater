"""
Update Summary Dialog
Shows results after update completion
Theme-aware: responds to light/dark mode changes
"""

import logging
import flet as ft

from dlss_updater.ui_flet.async_updater import UpdateResult
from dlss_updater.ui_flet.theme.theme_aware import ThemeAwareMixin, get_theme_registry
from dlss_updater.ui_flet.theme.colors import MD3Colors


class UpdateSummaryDialog(ThemeAwareMixin):
    """
    Dialog showing update results with tabs for different categories.
    Theme-aware: responds to light/dark mode changes.
    """

    def __init__(
        self,
        page: ft.Page,
        logger: logging.Logger,
        result: UpdateResult,
        scope=None,
        out_of_scope=None,
    ):
        self._page_ref = page
        self.logger = logger
        self.result = result
        self.scope = scope
        self.out_of_scope = out_of_scope or []

        # Theme registry setup
        self._registry = get_theme_registry()
        self._theme_priority = 70  # Dialogs are low priority (animate last)

        # Themed element references
        self._themed_elements: dict[str, ft.Control] = {}

    def get_themed_properties(self) -> dict[str, tuple[str, str]]:
        """Return themed property mappings for theme-aware updates."""
        return {}  # Dialog rebuilds on show, individual elements handle themes

    def _close_dialog(self, dialog, e=None):
        """Close dialog and unregister from theme system."""
        ft.context.disable_auto_update()
        self._unregister_theme_aware()
        self._page_ref.pop_dialog()

    # Footprint of the scope banner built by _build_scope_banner(), in px:
    # ~18px icon + 8px top padding + 8px bottom padding + 8px gap before the
    # summary text below it. Added to the dialog content's fixed height only
    # when a banner is actually shown, so the tab area isn't squeezed.
    _SCOPE_BANNER_HEIGHT = 18 + 8 + 8 + 8

    def _build_scope_banner(self, is_dark: bool) -> ft.Container | None:
        """Build the "this run was narrowed" banner, or None if it shouldn't show.

        Only shown when a scope was actually passed AND it excludes at least
        one technology — an unnarrowed run (scope=None, or scope covering
        everything) gets no banner at all.
        """
        if self.scope is None:
            return None

        from dlss_updater.update_scope import all_technologies

        everything = all_technologies()
        included = sorted(self.scope & everything)
        if len(included) >= len(everything):
            return None

        excluded = sorted(everything - self.scope)
        message = (
            f"This run covered {', '.join(included)} — "
            f"{', '.join(excluded)} excluded"
        )
        if self.out_of_scope:
            message += f" ({len(self.out_of_scope)} DLLs skipped)"

        return ft.Container(
            content=ft.Row(
                controls=[
                    ft.Icon(
                        ft.Icons.FILTER_ALT,
                        size=18,
                        color=MD3Colors.get_text_secondary(is_dark),
                    ),
                    ft.Text(
                        message,
                        size=12,
                        color=MD3Colors.get_text_secondary(is_dark),
                        expand=True,
                    ),
                ],
                spacing=8,
            ),
            padding=ft.Padding.symmetric(horizontal=12, vertical=8),
            bgcolor=MD3Colors.get_surface_container(is_dark),
            border_radius=8,
        )

    async def show(self):
        """Show the update summary dialog"""
        # Register for theme updates
        self._register_theme_aware()
        is_dark = self._registry.is_dark

        scope_banner = self._build_scope_banner(is_dark)

        # Create tabs for different result categories (Flet 0.80.4 TabBar/TabBarView pattern)
        tab_headers = []  # Tab labels/icons
        tab_contents = []  # Tab content controls

        # Tab 1: Updated Games
        if self.result.updated_games:
            updated_content = ft.Column(
                controls=[
                    ft.Container(
                        content=ft.Row(
                            controls=[
                                ft.Icon(ft.Icons.CHECK_CIRCLE, color=MD3Colors.get_success(is_dark), size=24),
                                ft.Text(
                                    f"{len(self.result.updated_games)} games updated successfully",
                                    size=16,
                                    weight=ft.FontWeight.BOLD,
                                    color=MD3Colors.get_text_primary(is_dark),
                                ),
                            ],
                            spacing=8,
                        ),
                        padding=ft.Padding.only(bottom=12),
                    ),
                    ft.Divider(color=MD3Colors.get_divider(is_dark)),
                    ft.Container(
                        content=ft.Column(
                            controls=[
                                ft.Text(game, size=14, color=MD3Colors.get_text_primary(is_dark))
                                for game in self.result.updated_games
                            ],
                            spacing=8,
                            scroll=ft.ScrollMode.AUTO,
                        ),
                        height=300,
                    ),
                ],
                spacing=8,
            )
            tab_headers.append(
                ft.Tab(
                    label=f"Updated ({len(self.result.updated_games)})",
                    icon=ft.Icons.CHECK_CIRCLE,
                )
            )
            tab_contents.append(ft.Container(content=updated_content, padding=16))

        # Tab 2: Skipped Games
        if self.result.skipped_games:
            skipped_content = ft.Column(
                controls=[
                    ft.Container(
                        content=ft.Row(
                            controls=[
                                ft.Icon(ft.Icons.SKIP_NEXT, color=MD3Colors.get_warning(is_dark), size=24),
                                ft.Text(
                                    f"{len(self.result.skipped_games)} games skipped",
                                    size=16,
                                    weight=ft.FontWeight.BOLD,
                                    color=MD3Colors.get_text_primary(is_dark),
                                ),
                            ],
                            spacing=8,
                        ),
                        padding=ft.Padding.only(bottom=12),
                    ),
                    ft.Divider(color=MD3Colors.get_divider(is_dark)),
                    ft.Container(
                        content=ft.Column(
                            controls=[
                                ft.Text(game, size=14, color=MD3Colors.get_text_primary(is_dark))
                                for game in self.result.skipped_games
                            ],
                            spacing=8,
                            scroll=ft.ScrollMode.AUTO,
                        ),
                        height=300,
                    ),
                ],
                spacing=8,
            )
            tab_headers.append(
                ft.Tab(
                    label=f"Skipped ({len(self.result.skipped_games)})",
                    icon=ft.Icons.SKIP_NEXT,
                )
            )
            tab_contents.append(ft.Container(content=skipped_content, padding=16))

        # Tab 3: Errors
        if self.result.errors:
            error_content = ft.Column(
                controls=[
                    ft.Container(
                        content=ft.Row(
                            controls=[
                                ft.Icon(ft.Icons.ERROR, color=MD3Colors.get_error(is_dark), size=24),
                                ft.Text(
                                    f"{len(self.result.errors)} errors occurred",
                                    size=16,
                                    weight=ft.FontWeight.BOLD,
                                    color=MD3Colors.get_text_primary(is_dark),
                                ),
                            ],
                            spacing=8,
                        ),
                        padding=ft.Padding.only(bottom=12),
                    ),
                    ft.Divider(color=MD3Colors.get_divider(is_dark)),
                    ft.Container(
                        content=ft.Column(
                            controls=[
                                ft.Container(
                                    content=ft.Column(
                                        controls=[
                                            ft.Text(
                                                error.get("game", "Unknown"),
                                                size=14,
                                                weight=ft.FontWeight.BOLD,
                                                color=MD3Colors.get_text_primary(is_dark),
                                            ),
                                            ft.Text(
                                                error.get("error", "Unknown error"),
                                                size=12,
                                                color=MD3Colors.get_text_secondary(is_dark),
                                            ),
                                        ],
                                        spacing=4,
                                    ),
                                    padding=ft.Padding.all(8),
                                    bgcolor=MD3Colors.get_surface_container(is_dark),
                                    border_radius=4,
                                )
                                for error in self.result.errors
                            ],
                            spacing=8,
                            scroll=ft.ScrollMode.AUTO,
                        ),
                        height=300,
                    ),
                ],
                spacing=8,
            )
            tab_headers.append(
                ft.Tab(
                    label=f"Errors ({len(self.result.errors)})",
                    icon=ft.Icons.ERROR,
                )
            )
            tab_contents.append(ft.Container(content=error_content, padding=16))

        # If no results at all, show empty state
        if not tab_headers:
            tab_headers.append(
                ft.Tab(
                    label="Results",
                    icon=ft.Icons.INFO,
                )
            )
            tab_contents.append(
                ft.Container(
                    content=ft.Column(
                        controls=[
                            ft.Icon(ft.Icons.INFO_OUTLINE, size=48, color=MD3Colors.get_text_secondary(is_dark)),
                            ft.Text("No games were processed", color=MD3Colors.get_text_secondary(is_dark)),
                        ],
                        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                        alignment=ft.MainAxisAlignment.CENTER,
                    ),
                    padding=ft.Padding.all(32),
                    height=300,
                )
            )

        # Summary header
        summary_text = []
        if self.result.updated_games:
            summary_text.append(f"{len(self.result.updated_games)} updated")
        if self.result.skipped_games:
            summary_text.append(f"{len(self.result.skipped_games)} skipped")
        if self.result.errors:
            summary_text.append(f"{len(self.result.errors)} errors")

        summary_str = " | ".join(summary_text) if summary_text else "No changes made"

        dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text("Update Complete", color=MD3Colors.get_text_primary(is_dark)),
            content=ft.Container(
                content=ft.Column(
                    controls=(
                        ([scope_banner, ft.Container(height=8)] if scope_banner else [])
                        + [
                            ft.Text(summary_str, size=14, color=MD3Colors.get_text_secondary(is_dark)),
                            ft.Container(height=8),
                            ft.Tabs(
                                length=len(tab_headers),
                                selected_index=0,
                                animation_duration=200,
                                content=ft.Column(
                                    expand=True,
                                    controls=[
                                        ft.TabBar(
                                            tabs=tab_headers,
                                            indicator_animation=ft.TabIndicatorAnimation.ELASTIC,
                                        ),
                                        ft.TabBarView(expand=True, controls=tab_contents),
                                    ],
                                ),
                            ),
                        ]
                    ),
                    spacing=0,
                ),
                width=700,
                height=450 + (self._SCOPE_BANNER_HEIGHT if scope_banner else 0),
            ),
            bgcolor=MD3Colors.get_surface(is_dark),
            actions=[
                ft.TextButton("Close", on_click=lambda e: self._close_dialog(dialog, e)),
            ],
        )

        self._page_ref.show_dialog(dialog)
