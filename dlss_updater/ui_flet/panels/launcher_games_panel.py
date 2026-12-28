"""
LauncherGamesPanel - Folders and detected games for a single launcher
Slide panel content shown when a LauncherCard's banner or "Manage folders"
button is tapped. Folder changes apply immediately, so there is no Save footer.
"""

import logging
from typing import TYPE_CHECKING

import flet as ft

from dlss_updater.config import LauncherPathName
from dlss_updater.launcher_folders import LauncherFolder, count_games_in_folder
from dlss_updater.models import GameCardData
from dlss_updater.ui_flet.components.slide_panel import PanelContentBase
from dlss_updater.ui_flet.theme.colors import MD3Colors
from dlss_updater.ui_flet.theme.theme_aware import ThemeAwareMixin, get_theme_registry

if TYPE_CHECKING:
    from dlss_updater.ui_flet.components.launcher_card import LauncherCard


class LauncherGamesPanel(ThemeAwareMixin, PanelContentBase):
    """
    Lists one launcher's folders (with add/remove/open, and an on/off switch
    for libraries Steam reports) above the games detected in them.

    The card owns the data and performs every change; it calls ``refresh()``
    on the panel afterwards.
    """

    # Above this many games the list becomes a ListView, which only builds the
    # tiles on screen. No item_extent: a tile's height depends on how many rows
    # its DLL badges wrap onto, and a fixed extent cut the badges off.
    VIRTUALIZATION_THRESHOLD = 20
    # The panel's outer content area already scrolls, so a long ListView gets
    # its own bounded viewport.
    _LIST_HEIGHT = 560

    def __init__(
        self,
        page: ft.Page,
        logger: logging.Logger,
        launcher_name: str,
        accent: str,
        card: "LauncherCard",
    ):
        """
        Args:
            page: Flet Page instance
            logger: Logger instance
            launcher_name: Display name of the launcher (e.g. "Steam Games")
            accent: The launcher's brand color, for the panel header wash
            card: The LauncherCard whose folders and games are shown
        """
        super().__init__(page, logger)

        self._registry = get_theme_registry()
        self._theme_priority = 60  # Panels animate later in cascade

        self._launcher_name = launcher_name
        self._accent = accent
        self._card = card
        self._root: ft.Column | None = None

        self._register_theme_aware()

    @property
    def title(self) -> str:
        return self._launcher_name

    @property
    def subtitle(self) -> str | None:
        return "Folders and detected games"

    @property
    def accent(self) -> str | None:
        """Brand accent for the header wash — the launcher's own brand color."""
        return self._accent

    @property
    def icon(self) -> str | None:
        """
        Generic gamepad glyph for the header watermark. Brand identity comes
        from the accent wash (see PanelContentBase.icon docstring), not this
        icon, so it stays a neutral Material glyph rather than the brand PNG.
        """
        return ft.Icons.SPORTS_ESPORTS

    @property
    def show_footer(self) -> bool:
        return False

    @property
    def width(self) -> int:
        return 520

    def build(self) -> ft.Control:
        self._root = ft.Column(controls=self._build_sections(), spacing=8)
        return self._root

    def refresh(self) -> None:
        """Redraw from the card's current folders and games."""
        if self._root is None:
            return
        self._root.controls = self._build_sections()
        try:
            self._root.update()
        except RuntimeError:
            pass  # not on the page (yet, or any more)

    async def on_close(self):
        if self._card._panel is self:
            self._card._panel = None
        self._unregister_theme_aware()

    async def apply_theme(self, is_dark: bool, delay_ms: int = 0) -> None:
        self.refresh()

    # ==================== SECTIONS ====================

    def _build_sections(self) -> list[ft.Control]:
        is_dark = self._registry.is_dark
        folders = self._card.folders
        from_steam = [f for f in folders if f.found_by_steam]
        added = [f for f in folders if not f.found_by_steam]
        is_steam = self._card.launcher_enum == LauncherPathName.STEAM

        sections: list[ft.Control] = []
        if is_steam:
            sections.append(self._section_title("Found by Steam", is_dark))
            sections.extend(self._create_folder_row(f, is_dark) for f in from_steam)
            if not from_steam:
                sections.append(self._note("No Steam install found.", is_dark))
        if added or not is_steam:
            sections.append(self._section_title("Added by you" if is_steam else "Folders", is_dark))
            sections.extend(self._create_folder_row(f, is_dark) for f in added)

        actions: list[ft.Control] = [
            ft.OutlinedButton(
                "Add folder",
                icon=ft.Icons.CREATE_NEW_FOLDER,
                on_click=self._card.on_add_subfolder_callback,
            )
        ]
        if not self._card.is_custom and self._card.launcher_enum != LauncherPathName.XBOX:
            actions.append(
                ft.TextButton(
                    "Detect again" if is_steam else "Auto-detect",
                    icon=ft.Icons.AUTO_FIX_HIGH,
                    on_click=self._card._on_auto_detect,
                )
            )
        sections.append(ft.Row(controls=actions, spacing=8, wrap=True))

        count = len(self._card.games_data)
        sections.append(ft.Divider(height=16, color=MD3Colors.get_divider(is_dark)))
        sections.append(self._section_title(f"Games ({count})", is_dark))
        sections.append(self._build_games(is_dark))
        return sections

    def _section_title(self, text: str, is_dark: bool) -> ft.Text:
        return ft.Text(
            text,
            size=13,
            weight=ft.FontWeight.W_600,
            color=MD3Colors.get_text_secondary(is_dark),
        )

    def _note(self, text: str, is_dark: bool) -> ft.Text:
        return ft.Text(text, size=12, color=MD3Colors.get_text_secondary(is_dark))

    def _create_folder_row(self, folder: LauncherFolder, is_dark: bool) -> ft.Container:
        """One folder: switch (Steam libraries), path, status, open, remove."""
        from dlss_updater.ui_flet.components.launcher_card import display_folder_path, open_folder

        status_color = MD3Colors.get_text_secondary(is_dark)
        if folder.excluded:
            status = "Off - not scanned or updated"
        elif not folder.available:
            status = "Not found - is the drive connected?"
            status_color = MD3Colors.get_warning(is_dark)
        else:
            count = count_games_in_folder(folder, (g.path for g in self._card.games_data))
            status = f"{count} game{'s' if count != 1 else ''}"

        async def on_toggle(e):
            await self._card.set_library_enabled(folder.path, bool(e.control.value))

        async def on_open(e):
            ft.context.disable_auto_update()
            await open_folder(self._page_ref, folder.path, self.logger, self._registry.is_dark)

        async def on_remove(e):
            await self._card.remove_folder(folder.path)

        path_text = display_folder_path(folder.path)
        controls: list[ft.Control] = []
        if folder.found_by_steam or folder.excluded:
            controls.append(
                ft.Semantics(
                    label=f"Include {path_text}",
                    content=ft.Switch(
                        value=not folder.excluded,
                        tooltip="Include this library",
                        on_change=on_toggle,
                    ),
                )
            )
        elif not folder.available:
            controls.append(
                ft.Icon(ft.Icons.WARNING_AMBER, size=20, color=MD3Colors.get_warning(is_dark))
            )
        else:
            controls.append(
                ft.Icon(
                    ft.Icons.FOLDER_OUTLINED,
                    size=20,
                    color=MD3Colors.get_on_surface_variant(is_dark),
                )
            )
        controls.append(
            ft.Column(
                controls=[
                    ft.Text(
                        path_text,
                        size=13,
                        color=MD3Colors.get_text_primary(is_dark),
                        no_wrap=True,
                        overflow=ft.TextOverflow.ELLIPSIS,
                        tooltip=folder.path,
                    ),
                    ft.Text(status, size=11, color=status_color),
                ],
                spacing=2,
                tight=True,
                expand=True,
            )
        )
        if folder.available:
            controls.append(
                ft.IconButton(
                    icon=ft.Icons.FOLDER_OPEN, icon_size=18, tooltip="Open folder", on_click=on_open
                )
            )
        if not folder.found_by_steam:
            controls.append(
                ft.IconButton(
                    icon=ft.Icons.CLOSE, icon_size=18, tooltip="Remove folder", on_click=on_remove
                )
            )
        return ft.Container(
            key=folder.path,
            content=ft.Row(
                controls=controls, spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER
            ),
            bgcolor=MD3Colors.get_surface_variant(is_dark),
            border_radius=8,
            padding=ft.Padding.symmetric(horizontal=10, vertical=6),
        )

    def _build_games(self, is_dark: bool) -> ft.Control:
        """The games list, or an empty state."""
        games = self._card.games_data
        if not games:
            return self._build_empty_state(is_dark)

        game_tiles: list[ft.Control] = [self._create_game_tile(game) for game in games]
        if len(games) > self.VIRTUALIZATION_THRESHOLD:
            return ft.ListView(controls=game_tiles, spacing=4, height=self._LIST_HEIGHT)
        # Small lists: direct controls, no virtualization overhead. Sized
        # naturally to content — the panel's outer content area scrolls.
        return ft.Column(controls=game_tiles, spacing=4)

    def _build_empty_state(self, is_dark: bool) -> ft.Control:
        """
        Empty state shown for configured-but-empty launchers (paths are set
        but no games have been detected yet) — distinct from the "no paths"
        case, which never opens this panel (see LauncherCard._on_banner_clicked()).
        """
        return ft.Container(
            content=ft.Column(
                controls=[
                    ft.Icon(
                        ft.Icons.GAMEPAD_OUTLINED,
                        size=48,
                        color=MD3Colors.get_text_secondary(is_dark),
                    ),
                    ft.Text(
                        "No games detected yet",
                        size=15,
                        weight=ft.FontWeight.W_500,
                        color=MD3Colors.get_text_primary(is_dark),
                        text_align=ft.TextAlign.CENTER,
                    ),
                    ft.Text(
                        "Run a scan to detect games in this launcher's configured folder(s).",
                        size=12,
                        color=MD3Colors.get_text_secondary(is_dark),
                        text_align=ft.TextAlign.CENTER,
                    ),
                ],
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=8,
            ),
            alignment=ft.Alignment.CENTER,
            padding=ft.Padding.symmetric(horizontal=24, vertical=48),
        )

    def _create_dll_badge(
        self,
        dll_type: str,
        current_ver: str,
        latest_ver: str | None,
        update_available: bool,
    ) -> ft.Container:
        """
        Create a lightweight Container-based DLL badge (replaces heavy ft.Chip).

        Migrated verbatim from the old LauncherCard._create_dll_badge() —
        performance rationale (Container+Row+Icon+Text = 4 controls vs
        Chip's internal 5+) still applies here.

        Args:
            dll_type: Type of DLL (DLSS, XESS, FSR, etc.)
            current_ver: Current version string
            latest_ver: Latest available version (if update available)
            update_available: Whether an update is available

        Returns:
            ft.Container styled as a badge with icon and text
        """
        dll_type_upper = dll_type.upper()
        if dll_type_upper == "DLSS":
            badge_bgcolor = "#76B900"  # NVIDIA green
        elif dll_type_upper == "XESS":
            badge_bgcolor = "#0071C5"  # Intel blue
        elif dll_type_upper == "FSR":
            badge_bgcolor = "#ED1C24"  # AMD red
        else:
            badge_bgcolor = MD3Colors.PRIMARY  # Default

        if update_available and latest_ver:
            label_text = f"{dll_type}: {current_ver} -> {latest_ver}"
            icon_name = ft.Icons.ARROW_UPWARD
        else:
            label_text = f"{dll_type}: {current_ver}"
            icon_name = ft.Icons.CHECK

        return ft.Container(
            content=ft.Row(
                controls=[
                    ft.Icon(icon_name, size=14, color=ft.Colors.WHITE),
                    ft.Text(
                        label_text,
                        size=11,
                        color=ft.Colors.WHITE,
                        weight=ft.FontWeight.W_500,
                    ),
                ],
                spacing=4,
                tight=True,
            ),
            bgcolor=badge_bgcolor,
            padding=ft.Padding.symmetric(horizontal=8, vertical=4),
            border_radius=16,
            height=26,
        )

    def _create_game_tile(self, game: GameCardData) -> ft.Container:
        """
        Create a flat Container-based game tile showing DLL info as badges.

        Migrated verbatim from the old LauncherCard._create_game_tile() —
        flat Container+Row layout (vs a heavier ListTile) still applies.

        Args:
            game: GameCardData with name, path, and dlls

        Returns:
            ft.Container with game name and DLL badges in a flat layout
        """
        dll_badges = []
        has_updates = False

        for dll in game.dlls:
            if dll.update_available:
                has_updates = True

            dll_badges.append(
                self._create_dll_badge(
                    dll_type=dll.dll_type,
                    current_ver=dll.current_version,
                    latest_ver=dll.latest_version,
                    update_available=dll.update_available,
                )
            )

        if dll_badges:
            badges_content: ft.Control = ft.Row(
                controls=dll_badges,
                spacing=6,
                wrap=True,
            )
        else:
            badges_content = ft.Text(
                "No DLLs detected",
                size=11,
                color=ft.Colors.GREY,
            )

        icon_color = ft.Colors.ORANGE if has_updates else MD3Colors.PRIMARY

        return ft.Container(
            content=ft.Row(
                controls=[
                    ft.Icon(ft.Icons.VIDEOGAME_ASSET, size=20, color=icon_color),
                    ft.Column(
                        controls=[
                            ft.Text(
                                game.name,
                                size=13,
                                weight=ft.FontWeight.W_500,
                            ),
                            badges_content,
                        ],
                        spacing=2,
                        tight=True,
                        expand=True,
                    ),
                ],
                spacing=12,
                vertical_alignment=ft.CrossAxisAlignment.START,
            ),
            padding=ft.Padding.symmetric(horizontal=0, vertical=6),
        )

    async def on_save(self) -> bool:
        """
        Never called: the panel has no footer, and changes apply immediately.
        """
        return True
