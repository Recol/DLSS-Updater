"""
Launcher Card Component
Banner-card grid tile showing launcher configuration status. Detected games
have moved to the slide panel (LauncherGamesPanel) — see hero_surface.py
for the shared banner/pill/wash primitives this design reuses.

Hero design (Option B — "banner card"): the card is a Column of
[fixed-height banner Stack, fixed-height footer]. The banner carries a
strong brand-color wash + a large circular brand-glyph badge + the
launcher's name and folder summary; the footer holds the "Manage folders"
button, the compact "Add Folder" button, and the kebab menu. Tapping the
banner or "Manage folders" opens LauncherGamesPanel, which lists every folder
and game (or the browse dialog when there are no folders yet) — see
game_card.py's banner+footer anatomy for the idiom this mirrors.
"""

import logging
import os
import subprocess
from pathlib import Path
from typing import Callable

import anyio
import flet as ft

from dlss_updater.concurrency_limiters import thread_io
from dlss_updater.config import LauncherPathName, config_manager
from dlss_updater.platform_utils import IS_WINDOWS, IS_LINUX
from dlss_updater.launcher_folders import (
    LAUNCHER_DB_NAMES,
    LauncherFolder,
    get_launcher_folders,
    hidden_game_filter,
    remove_launcher_folders,
    set_steam_library_excluded,
    steam_library_root,
)
from dlss_updater.models import GameCardData
from dlss_updater.ui_flet.theme.colors import Animations, MD3Colors, LauncherColors
from dlss_updater.ui_flet.theme.theme_aware import ThemeAwareMixin, get_theme_registry
from dlss_updater.ui_flet.components.hero_surface import (
    build_brand_wash,
    build_pill,
    themed_accent,
)
from dlss_updater.ui_flet.components.slide_panel import PanelManager
from dlss_updater.ui_flet.components.snackbar import show_snackbar

# ==================== BANNER GEOMETRY ====================
# Fixed banner height (top identity zone) — big enough for the large brand
# badge + two lines of identity text without cramping either.
BANNER_HEIGHT = 132

# Large circular brand badge diameter. Full-bleed (BoxFit.COVER, no inset) —
# see _build_brand_badge() for why this fixes the square-tile-in-circle clash
# the old inset avatar had (GOG / Battle.net square tiles fighting an 8px
# inner radius inside a circular frame).
_BADGE_SIZE = 84

# Banner wash opacity — noticeably stronger than the old row wash (0.15/0.10)
# since the banner IS the card's brand identity now, not a subtle tint behind
# an ExpansionTile row. Tuned to sit between hero_surface's row-wash defaults
# and hub_card's full-strength hero wash.
_BANNER_WASH_OPACITY_DARK = 0.42
_BANNER_WASH_OPACITY_LIGHT = 0.26

# Opacity applied to the whole shell when the launcher has no path configured.
_UNCONFIGURED_OPACITY = 0.6

# ==================== CUSTOM-FOLDER ACCENT ====================
# Custom folders have no brand, so they borrow a neutral STEEL accent instead
# of the primary teal LauncherColors hands them. Two reasons: the teal IS the
# app's primary, so a teal-washed tile reads as selected/interactive when it
# is neither; and a strongly branded wash on an unbranded tile invites the eye
# to hunt for a logo that isn't there. Steel keeps custom folders in the same
# visual family as the branded tiles — identical wash mechanism, identical
# badge treatment (Material star-folder glyph in a filled circle), just
# calmer. Paired (dark, light) in the THEMED convention — see themed_accent().
_CUSTOM_ACCENT: tuple[str, str] = ("#7C8A99", "#8895A3")

# ==================== FOOTER GEOMETRY ====================
# Fixed footer height, matching game_card.py's 52px footer idiom (there:
# FOOTER_CONTENT_HEIGHT=36 + FOOTER_V_PADDING=8*2=52), a touch taller. It never
# grows with the number of folders: those are listed in LauncherGamesPanel.
FOOTER_CONTENT_HEIGHT = 40
FOOTER_V_PADDING = 8
FOOTER_HEIGHT = FOOTER_CONTENT_HEIGHT + FOOTER_V_PADDING * 2  # 56px

# ==================== BRAND ICON RESOLUTION ====================
# Real brand PNGs live in `dlss_updater/icons/`. Resolved relative to this
# package file (not cwd) so it survives a frozen PyInstaller build: the specs
# bundle the whole `dlss_updater` package as a data dir (`('dlss_updater',
# 'dlss_updater')` in DLSS_Updater.spec / DLSS_Updater_MSI.spec, equivalent
# `dlss_updater/icons/*.png -> icons/` copy on Linux), so `dlss_updater/icons`
# ships intact under `_internal/dlss_updater/icons` next to this very file.
# No existing resource_path()/_MEIPASS helper was found elsewhere in the
# codebase (checked main.py, utils.py, exe_resolver.py) — this is the first
# bundled-asset lookup of its kind, so it establishes the pattern locally.
_ICONS_DIR = Path(__file__).resolve().parent.parent.parent / "icons"

# Launcher key (LauncherPathName.name, e.g. "STEAM") -> brand PNG filename.
# Mirrors LauncherColors._MAPPING's key convention for consistency. Custom
# folders (CUSTOM1-4) are intentionally absent — they have no brand and keep
# the Material "folder" glyph.
_BRAND_ICON_FILES: dict[str, str] = {
    "STEAM": "steam.png",
    "EA": "ea.png",
    "EPIC": "epic.png",
    "UBISOFT": "ubisoft.png",
    "GOG": "gog.png",
    "BATTLENET": "battlenet.png",
    "XBOX": "xbox.png",
}

# Defensive fallback for the (unexpected) case where launcher_key doesn't hit
# _BRAND_ICON_FILES directly — substring-matched against the display name,
# case-insensitively. Phrases are chosen to avoid false positives (e.g. bare
# "ea" would match inside unrelated words).
_BRAND_NAME_HINTS: list[tuple[str, str]] = [
    ("steam", "steam.png"),
    ("epic", "epic.png"),
    ("gog", "gog.png"),
    ("ubisoft", "ubisoft.png"),
    ("xbox", "xbox.png"),
    ("battle.net", "battlenet.png"),
    ("battlenet", "battlenet.png"),
    ("ea games", "ea.png"),
    ("ea launcher", "ea.png"),
]


def _resolve_brand_icon_path(launcher_key: str, display_name: str) -> str | None:
    """
    Resolve the absolute path to a launcher's brand PNG, or ``None`` when
    there isn't one (custom folders, or an unrecognized launcher — both fall
    back to the existing Material icon rendering, unchanged).
    """
    filename = _BRAND_ICON_FILES.get(launcher_key.upper())
    if filename is None:
        lowered = display_name.lower()
        for hint, hinted_filename in _BRAND_NAME_HINTS:
            if hint in lowered:
                filename = hinted_filename
                break
    if filename is None:
        return None
    path = _ICONS_DIR / filename
    return str(path) if path.exists() else None


def summarize_folders(folders: list[LauncherFolder]) -> str:
    """One-line folder summary, e.g. "7 libraries · 1 off · 1 unavailable"."""
    if not folders:
        return "No folders set up"

    def counted(n: int, one: str, many: str) -> str:
        return f"{n} {one if n == 1 else many}"

    active = [f for f in folders if not f.excluded]
    libraries = sum(1 for f in active if f.found_by_steam)
    added = len(active) - libraries
    off = len(folders) - len(active)
    unavailable = sum(1 for f in active if not f.available)

    parts = []
    if libraries:
        parts.append(counted(libraries, "library", "libraries"))
    if added:
        parts.append(counted(added, "folder", "folders"))
    if off:
        parts.append(f"{off} off")
    if unavailable:
        parts.append(f"{unavailable} unavailable")
    return " · ".join(parts)


def display_folder_path(path: str) -> str:
    """Path without the ``steamapps/common`` tail every Steam folder shares."""
    return str(steam_library_root(path))


async def open_folder(page: ft.Page, path: str, logger: logging.Logger, is_dark: bool) -> None:
    """Open ``path`` in the system file manager (non-blocking)."""
    try:
        if IS_WINDOWS:
            await anyio.to_thread.run_sync(os.startfile, path, limiter=thread_io)
        elif IS_LINUX:
            # xdg-open exits as soon as it has handed the path over
            await anyio.run_process(
                ['xdg-open', path],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except Exception as ex:
        logger.error(f"Failed to open path in file manager: {ex}")
        show_snackbar(page, f"Could not open: {path}", tone="error", is_dark=is_dark)


class LauncherCard(ThemeAwareMixin, ft.Container):
    """
    Banner-card grid tile for launcher configuration.

    Card shell: `self` (a Container) provides the rounded, clipped card body
    — a Column of [banner, footer]. The banner (`self._banner`) carries the
    brand wash + large circular badge + identity text and is itself the tap
    target that opens the detected-games slide panel (LauncherGamesPanel).
    The footer (`self._footer`) holds Manage folders, Add Folder, and the
    kebab menu.

    Performance: Uses is_isolated=True to prevent parent update() from including
    this control's changes. Must call self.update() manually for changes.
    """

    def is_isolated(self):
        """Isolated controls are excluded from parent's update digest."""
        return True

    def __init__(
        self,
        name: str,
        launcher_enum: LauncherPathName,
        icon: str,
        is_custom: bool,
        on_reset: Callable,
        on_add_subfolder: Callable,  # New: callback for adding sub-folder
        page: ft.Page,
        logger: logging.Logger,
        on_path_removed: Callable | None = None,
        on_library_toggled: Callable | None = None,
    ):
        # Store instance variables
        self.name_str = name
        self.launcher_enum = launcher_enum
        self.icon_name = icon
        self.is_custom = is_custom

        # Real brand PNG for this launcher (None for custom folders / unknown
        # launchers, which keep the Material `icon_name` glyph throughout).
        self._brand_icon_path: str | None = _resolve_brand_icon_path(
            launcher_enum.name, name
        )
        self.on_reset_callback = on_reset
        self.on_add_subfolder_callback = on_add_subfolder
        self._page_ref = page
        self.logger = logger
        self.on_path_removed_callback = on_path_removed
        self.on_library_toggled_callback = on_library_toggled

        # Track whether control has been added to the page
        self._attached = False

        # Folder state, loaded by refresh_folders(). current_paths is the
        # subset that is switched on.
        self.folders: list[LauncherFolder] = []
        self.current_paths: list[str] = []
        self._is_hidden: Callable[[str, str], bool] | None = None

        # all_games is everything the last scan found; games_data leaves out
        # games in switched-off libraries and removed folders.
        self.all_games: list[GameCardData] = []
        self.games_data: list[GameCardData] = []
        self.games_count: int = 0

        # The open LauncherGamesPanel, kept in step with this card.
        self._panel = None

        # Get theme registry and state
        self._registry = get_theme_registry()
        self._theme_priority = 25  # Cards are mid-priority
        is_dark = self._registry.is_dark

        # Accent (used by banner wash, badge fill, count pill, and the panel
        # accent). Theme-dependent for custom folders — see _resolve_accent().
        self.brand_color = self._resolve_accent(is_dark)

        # Game-count pill ref (populated/toggled by _update_header_pill();
        # None both before the first refresh_folders()/set_games() call and
        # whenever unconfigured).
        self.game_count_pill: ft.Container | None = None

        # Build banner + footer
        self._banner = self._build_banner(is_dark)
        self._footer = self._build_footer(is_dark)

        # Semantics wraps the banner at placement only — self._banner itself
        # stays the plain Container that _apply_configured_state() and
        # _update_folder_display() mutate (.gradient/.tooltip/.bgcolor/
        # .content.controls[0].content). The label is kept in sync with the
        # tooltip wherever the latter changes (see _update_folder_display()).
        self._banner_semantics = ft.Semantics(
            content=self._banner,
            label=self._banner.tooltip,
            button=True,
            focusable=True,
        )

        card_body = ft.Column(
            controls=[self._banner_semantics, self._footer],
            spacing=0,
        )

        # Right-click context menu wrapping the whole card body (banner +
        # footer). secondary_items = right mouse button; footer children
        # (Manage folders, Add Folder, the kebab menu) keep
        # their own on_click behaviour — same idiom as game_card.py's
        # ContextMenu wrap. Unlike game_card.py, no expand=True here:
        # LauncherCard sits in a ResponsiveRow and is sized intrinsically by
        # its fixed BANNER_HEIGHT + FOOTER_HEIGHT children, not by a GridView
        # cell imposing a bounded height for an expand chain to reach —
        # asking this Container's content to expand with no bounded ancestor
        # providing that space would be a geometry change, not a preservation
        # of it.
        self._context_menu = ft.ContextMenu(
            content=card_body,
            secondary_items=self._build_menu_items(),
        )

        # Outer card shell: rounded, clipped Container wrapping banner+footer.
        super().__init__(
            content=self._context_menu,
            border_radius=12,
            clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
            bgcolor=MD3Colors.get_surface(is_dark),
            animate_opacity=ft.Animation(150, ft.AnimationCurve.EASE_OUT),
            animate_scale=Animations.SCALE,
            on_hover=self._on_hover,
        )

        # Dim the shell if unconfigured (current_paths is empty at this point)
        self._apply_configured_state(is_dark)

        # NOTE: custom folders deliberately carry NO outline border. The old
        # 1px primary-teal border read as a keyboard-focus ring parked next to
        # the borderless branded tiles; the steel wash + badge above is what
        # sets them apart now, and they read as first-class tiles because of it.

        # Register for theme updates
        self._register_theme_aware()

    def _on_hover(self, e):
        """Lift slightly under the pointer, like the hub's cards."""
        self.scale = 1.01 if e.data else 1.0
        self.update()

    def did_mount(self):
        """Called when control is added to the page."""
        self._attached = True

    @property
    def name(self) -> str:
        """Property for backward compatibility - returns the launcher name"""
        return self.name_str

    # ==================== ACCENT ====================

    def _resolve_accent(self, is_dark: bool) -> str:
        """Wash / badge / panel accent for this launcher.

        Branded launchers keep their theme-independent brand color. Custom
        folders use the neutral steel pair (_CUSTOM_ACCENT), which has a
        light-mode variant and therefore has to be re-resolved on every theme
        change — see apply_theme().
        """
        if self.is_custom:
            return themed_accent(_CUSTOM_ACCENT, is_dark)
        return LauncherColors.get_color(self.launcher_enum.name)

    # ==================== CONFIGURED / DIMMED STATE ====================

    def _current_banner_wash_opacity(self, is_dark: bool) -> float:
        """Banner wash opacity for the current configured state (halved when unconfigured)."""
        base = _BANNER_WASH_OPACITY_DARK if is_dark else _BANNER_WASH_OPACITY_LIGHT
        return base if self.current_paths else base / 2

    def _apply_configured_state(self, is_dark: bool) -> None:
        """
        Dim the whole shell when no path is configured; restore full strength
        once one is. Called from refresh_folders(), which every folder change
        goes through.
        """
        configured = bool(self.current_paths)
        self._banner.gradient = build_brand_wash(
            self.brand_color, is_dark, opacity=self._current_banner_wash_opacity(is_dark)
        )
        self.opacity = 1.0 if configured else _UNCONFIGURED_OPACITY

    # ==================== BANNER ====================

    def _build_brand_badge(self, is_dark: bool, size: int = _BADGE_SIZE) -> ft.Container:
        """
        Large circular brand badge for the banner.

        ICON FIX: the brand PNGs are square tiles. Rendering them full-bleed
        (BoxFit.COVER, no inset padding, no inner radius) inside a
        border_radius=size/2 clipped Container makes the tile's own
        background become the circle fill — no square corners poking out,
        no colored circle showing behind an inset image (the old avatar's
        GOG/Battle.net clash). Custom folders keep a Material glyph in a
        brand-colored filled circle, unchanged in spirit from before.
        """
        if self._brand_icon_path:
            content: ft.Control = ft.Image(
                src=self._brand_icon_path,
                width=size,
                height=size,
                fit=ft.BoxFit.COVER,
            )
            bgcolor = None  # tile's own background fills the circle
        else:
            content = ft.Icon(self.icon_name, size=round(size * 0.45), color=ft.Colors.WHITE)
            bgcolor = self.brand_color

        return ft.Container(
            content=content,
            width=size,
            height=size,
            bgcolor=bgcolor,
            border_radius=size / 2,
            clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
            alignment=ft.Alignment.CENTER,
            shadow=ft.BoxShadow(
                spread_radius=0,
                blur_radius=8,
                offset=ft.Offset(0, 3),
                color=ft.Colors.with_opacity(0.35, ft.Colors.BLACK),
            ),
        )

    def _build_banner(self, is_dark: bool) -> ft.Container:
        """
        Build the fixed-height banner: brand wash + large circular badge
        (center-right) + game-count pill (top-left) + name/status identity
        (bottom-left). The whole banner is the tap target that opens
        LauncherGamesPanel (or the browse dialog when unconfigured) — see
        _on_banner_clicked().
        """
        self._badge = self._build_brand_badge(is_dark)
        badge_layer = ft.Container(
            content=self._badge,
            alignment=ft.Alignment.CENTER_RIGHT,
            padding=ft.Padding.only(right=18),
            expand=True,
        )

        # Game-count pill — top-left, refreshed by _update_header_pill().
        # Empty (no controls) when unconfigured, matching the old "hidden
        # entirely" behavior.
        self._pill_row = ft.Row(controls=[], vertical_alignment=ft.CrossAxisAlignment.CENTER)
        pill_layer = ft.Container(
            content=self._pill_row,
            left=0,
            top=0,
            right=0,
            padding=ft.Padding.only(left=16, top=14),
        )

        # Identity — bottom-left. `right` reserves room so the name/status
        # text ellipsizes before it would ever overlap the badge, rather
        # than the two visually colliding.
        self.title_text = ft.Text(
            self.name_str,
            size=17,
            weight=ft.FontWeight.W_600,
            color=MD3Colors.get_on_surface(is_dark),
            no_wrap=True,
            overflow=ft.TextOverflow.ELLIPSIS,
        )
        self.status_icon = ft.Icon(
            ft.Icons.INFO_OUTLINE,
            color=ft.Colors.GREY,
            size=14,
        )
        self.path_text = ft.Text(
            "No folders set up",
            size=12,
            color=MD3Colors.get_on_surface_variant(is_dark),
            max_lines=1,
            overflow=ft.TextOverflow.ELLIPSIS,
            expand=True,  # ellipsize beside the badge, never run under it
        )
        status_row = ft.Row(
            controls=[self.status_icon, self.path_text],
            spacing=4,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        identity_col = ft.Column(
            controls=[self.title_text, status_row],
            spacing=3,
            tight=True,
        )
        identity_layer = ft.Container(
            content=identity_col,
            left=0,
            bottom=0,
            right=_BADGE_SIZE + 24,  # keep clear of the badge
            padding=ft.Padding.only(left=16, right=8, bottom=14),
        )

        banner_stack = ft.Stack(
            controls=[badge_layer, pill_layer, identity_layer],
            expand=True,
        )

        return ft.Container(
            content=banner_stack,
            height=BANNER_HEIGHT,
            bgcolor=MD3Colors.get_surface(is_dark),
            gradient=build_brand_wash(
                self.brand_color, is_dark, opacity=self._current_banner_wash_opacity(is_dark)
            ),
            clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
            ink=True,
            on_click=self._on_banner_clicked,
            tooltip="View folders and games" if self.folders else "Add a game folder",
        )

    async def _on_banner_clicked(self, e):
        """
        Banner / Manage folders tap: launchers with no folders open the same browse flow as the
        old empty-state "add folder" zone (no dead-feeling click); configured
        launchers open LauncherGamesPanel (empty-state message inside the
        panel itself when paths are set but no games have been detected yet).
        """
        if not self.folders:
            await self.on_add_subfolder_callback(e)
            return
        await self._open_games_panel()

    async def _open_games_panel(self):
        """Open the slide panel listing this launcher's folders and games."""
        from dlss_updater.ui_flet.panels.launcher_games_panel import LauncherGamesPanel

        panel = LauncherGamesPanel(
            page=self._page_ref,
            logger=self.logger,
            launcher_name=self.name_str,
            accent=self.brand_color,
            card=self,
        )
        self._panel = panel
        panel_manager = PanelManager.get_instance(self._page_ref, self.logger)
        await panel_manager.show_content(panel)

    def _update_header_pill(self) -> None:
        """
        Refresh the banner's top-left game-count pill.

        Hidden entirely when unconfigured (no paths) — the dimmed shell
        already communicates "not set up" without a redundant badge. Uses a
        translucent black scrim (not a theme surface color) for the neutral
        "0 games" state so it stays legible against the banner's brand wash
        at any strength/theme — mirrors game_card.py's overlay-cluster
        buttons (ignore/resolve/kebab), which use the same idiom for
        controls that sit on top of variable-color art.
        """
        if not self.current_paths:
            self._pill_row.controls = []
            self.game_count_pill = None
            return
        label = f"{self.games_count} game{'s' if self.games_count != 1 else ''}"
        if self.games_count == 0:
            self.game_count_pill = build_pill(
                label,
                bgcolor=ft.Colors.with_opacity(0.45, ft.Colors.BLACK),
                text_color=ft.Colors.WHITE,
            )
        else:
            self.game_count_pill = build_pill(label, bgcolor=self.brand_color)
        self._pill_row.controls = [self.game_count_pill]

    # ==================== FOOTER ====================

    def _build_menu_items(self) -> list[ft.PopupMenuItem]:
        """Build the launcher actions shared by the kebab menu (self.config_menu)
        and the right-click context menu's secondary_items (self._context_menu).

        Single source so the two menus can never drift apart. Returns a FRESH
        list of PopupMenuItem instances on every call — a Flet control
        instance cannot appear at two places in the control tree, so each
        menu needs its own independently-built items, not a shared list.
        """
        open_folder_text = "Open in Explorer" if IS_WINDOWS else "Open in File Manager"
        clear_text = (
            "Remove Added Folders" if self.launcher_enum == LauncherPathName.STEAM else "Clear All"
        )
        return [
            ft.PopupMenuItem(content="Copy Path(s)", icon=ft.Icons.CONTENT_COPY, on_click=self._on_copy_paths),
            ft.PopupMenuItem(content=open_folder_text, icon=ft.Icons.FOLDER_OPEN, on_click=self._on_open_explorer),
            ft.PopupMenuItem(content="Auto-Detect", icon=ft.Icons.AUTO_FIX_HIGH, on_click=self._on_auto_detect),
            ft.PopupMenuItem(),  # Divider
            ft.PopupMenuItem(content=clear_text, icon=ft.Icons.DELETE_OUTLINE, on_click=self.on_reset_callback),
        ]

    def _build_footer(self, is_dark: bool) -> ft.Container:
        """
        Build the fixed-height footer: Manage folders + compact Add Folder +
        kebab menu. Mirrors game_card.py's fixed-footer idiom.
        """
        self.manage_icon = ft.Icon(
            ft.Icons.FOLDER_OUTLINED, size=18, color=MD3Colors.get_on_surface_variant(is_dark)
        )
        self.manage_text = ft.Text(
            "Add a game folder",
            size=12,
            color=MD3Colors.get_on_surface(is_dark),
            no_wrap=True,
            overflow=ft.TextOverflow.ELLIPSIS,
            expand=True,
        )
        self.manage_btn = ft.Container(
            content=ft.Row(
                controls=[self.manage_icon, self.manage_text],
                spacing=8,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            expand=True,
            height=FOOTER_CONTENT_HEIGHT,
            padding=ft.Padding.symmetric(horizontal=8),
            border_radius=8,
            ink=True,
            on_click=self._on_banner_clicked,
        )

        # Compact icon-only Add Folder (tooltip carries the label).
        self.add_subfolder_btn = ft.IconButton(
            icon=ft.Icons.CREATE_NEW_FOLDER,
            icon_size=18,
            icon_color=MD3Colors.PRIMARY,
            tooltip="Add Folder",
            on_click=self.on_add_subfolder_callback,
            style=ft.ButtonStyle(padding=ft.Padding.all(6)),
            width=32,
            height=32,
        )

        # Kebab menu — every action from Option A preserved. The standalone
        # "Reset" TextButton is dropped (it duplicated "Clear All" below;
        # see report) to make room in the tight fixed-height footer.
        # Items come from _build_menu_items() (single source shared with the
        # right-click context menu — see __init__'s ft.ContextMenu wrap).
        self.config_menu = ft.PopupMenuButton(
            icon=ft.Icons.MORE_VERT,
            icon_color=MD3Colors.get_on_surface_variant(is_dark),
            tooltip="More options",
            items=self._build_menu_items(),
            popup_animation_style=ft.AnimationStyle(
                duration=ft.Duration(milliseconds=180),
                curve=ft.AnimationCurve.EASE_OUT,
            ),
        )

        footer_row = ft.Row(
            controls=[self.manage_btn, self.add_subfolder_btn, self.config_menu],
            spacing=2,
            wrap=False,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )

        return ft.Container(
            content=footer_row,
            height=FOOTER_HEIGHT,
            padding=ft.Padding.symmetric(horizontal=10, vertical=FOOTER_V_PADDING),
            border=ft.Border.only(top=ft.BorderSide(1, MD3Colors.get_divider(is_dark))),
        )

    async def refresh_folders(self) -> None:
        """Reload this launcher's folders and redraw the card (and its open panel).

        Every folder change goes through here: the list is rebuilt from the
        config, and for Steam from Steam's own library list.
        """
        def _load():
            return get_launcher_folders(self.launcher_enum), hidden_game_filter()

        self.folders, self._is_hidden = await anyio.to_thread.run_sync(_load, limiter=thread_io)
        self.current_paths = [f.path for f in self.folders if not f.excluded]
        self._apply_games_filter()

        self._apply_configured_state(self._registry.is_dark)
        self._update_folder_display()  # ends with the card's single update()
        self._refresh_panel()

    def _refresh_panel(self) -> None:
        if self._panel is not None:
            self._panel.refresh()

    async def remove_folder(self, path: str) -> None:
        """Remove a user-added folder."""
        self.logger.info(f"Removing path from {self.name_str}: {path}")
        await anyio.to_thread.run_sync(
            remove_launcher_folders, self.launcher_enum, [path], limiter=thread_io
        )
        await self.refresh_folders()

        # Parent refreshes the other views and offers Undo
        if self.on_path_removed_callback:
            await self.on_path_removed_callback(self.name_str, self.launcher_enum, path)

    async def set_library_enabled(self, path: str, enabled: bool) -> None:
        """Switch a Steam library on or off."""
        self.logger.info(f"Steam library {path} switched {'on' if enabled else 'off'}")
        await anyio.to_thread.run_sync(
            set_steam_library_excluded, path, not enabled, limiter=thread_io
        )
        await self.refresh_folders()
        if self.on_library_toggled_callback:
            await self.on_library_toggled_callback(path, enabled)

    def _update_folder_display(self) -> None:
        """Refresh the folder summary, footer label and banner tooltip."""
        is_dark = self._registry.is_dark

        self.path_text.value = summarize_folders(self.folders)
        self.path_text.tooltip = self.path_text.value
        missing = [f.path for f in self.folders if not f.available and not f.excluded]
        if not self.folders:
            # NOTE: the field is `icon`, NOT `name` — ft.Icon has no `name`
            # field, so a `.name =` write is silently dropped (see CLAUDE.md).
            self.status_icon.icon = ft.Icons.INFO_OUTLINE
            self.status_icon.color = ft.Colors.GREY
            self.status_icon.tooltip = None
            self.path_text.color = MD3Colors.get_on_surface_variant(is_dark)
        else:
            self.path_text.color = MD3Colors.get_on_surface(is_dark)
            if missing:
                self.status_icon.icon = ft.Icons.WARNING_AMBER
                self.status_icon.color = MD3Colors.get_warning(is_dark)
                self.status_icon.tooltip = "Not found:\n" + "\n".join(missing)
            else:
                self.status_icon.icon = ft.Icons.CHECK_CIRCLE
                self.status_icon.color = MD3Colors.get_success(is_dark)
                self.status_icon.tooltip = "All folders found"

        if not self.folders:
            self.manage_text.value = "Add a game folder"
            self.manage_btn.tooltip = None
        elif len(self.folders) == 1:
            self.manage_text.value = display_folder_path(self.folders[0].path)
            self.manage_btn.tooltip = self.folders[0].path
        else:
            self.manage_text.value = "Manage folders"
            self.manage_btn.tooltip = "\n".join(f.path for f in self.folders)
        self.manage_text.color = MD3Colors.get_on_surface(is_dark)
        self.manage_icon.color = MD3Colors.get_on_surface_variant(is_dark)

        # Refresh the header pill and banner tooltip to match
        self._update_header_pill()
        self._banner.tooltip = "View folders and games" if self.folders else "Add a game folder"
        self._banner_semantics.label = self._banner.tooltip

        if self._attached:
            self.update()

    def _apply_games_filter(self) -> None:
        is_hidden = self._is_hidden
        launcher = LAUNCHER_DB_NAMES.get(self.launcher_enum, "")
        self.games_data = (
            self.all_games if is_hidden is None
            else [g for g in self.all_games if not is_hidden(launcher, g.path)]
        )
        self.games_count = len(self.games_data)

    async def set_games(self, games_data: list[GameCardData]):
        """
        Store the detected game list for this launcher and refresh the
        game-count pill.

        Tile-building has moved to LauncherGamesPanel (opened by tapping the
        banner — see _open_games_panel()); this method only keeps the data
        for that panel to consume and updates the lightweight count pill,
        matching CLAUDE.md's "content detachment" spirit — no offscreen
        control tree is built until the user actually asks to see it.

        Args:
            games_data: List of GameCardData (name, path, dlls) — see
                main_view._populate_launcher_cards() for how this is built.
        """
        self.all_games = games_data or []
        self._apply_games_filter()

        self._update_header_pill()

        if self._attached:
            self.update()
        self._refresh_panel()

    async def _on_copy_paths(self, e):
        """Copy all configured paths to clipboard"""
        ft.context.disable_auto_update()
        if self.current_paths:
            paths_text = "\n".join(self.current_paths)
            try:
                await ft.Clipboard().set(paths_text)
            except Exception as ex:
                self.logger.warning(f"Clipboard operation failed: {ex}")
                show_snackbar(
                    self._page_ref, "Failed to copy to clipboard",
                    tone="error", is_dark=self._registry.is_dark,
                )
            else:
                show_snackbar(
                    self._page_ref, "Paths copied to clipboard",
                    tone="success", is_dark=self._registry.is_dark,
                )

    async def _on_open_explorer(self, e):
        """Open the launcher's folder, or the folder list when there are several."""
        if len(self.current_paths) > 1:
            await self._open_games_panel()
        elif self.current_paths:
            await open_folder(
                self._page_ref, self.current_paths[0], self.logger, self._registry.is_dark
            )

    async def _on_auto_detect(self, e):
        """Look for this launcher's install folder (Steam: re-read its library list)."""
        ft.context.disable_auto_update()
        # Card changes are flushed by refresh_folders(); the snackbar goes
        # through page.show_dialog().
        if self.launcher_enum == LauncherPathName.STEAM:
            await self.refresh_folders()
            found = sum(1 for f in self.folders if f.found_by_steam)
            if found:
                msg = f"Found {found} Steam {'library' if found == 1 else 'libraries'}"
                tone = "success"
            else:
                msg = "Could not find a Steam install"
                tone = "error"
        else:
            from dlss_updater.scanner import auto_detect_launcher_path

            tone = "info"
            detected = await anyio.to_thread.run_sync(
                auto_detect_launcher_path, self.launcher_enum, limiter=thread_io
            )
            if not detected:
                msg = "Could not auto-detect path"
                tone = "error"
            elif config_manager.add_launcher_path(self.launcher_enum, detected):
                await self.refresh_folders()
                msg = f"Detected: {detected}"
                tone = "success"
            else:
                msg = "Path already configured"
        show_snackbar(self._page_ref, msg, tone=tone, is_dark=self._registry.is_dark)

    async def apply_theme(self, is_dark: bool, delay_ms: int = 0) -> None:
        """Apply theme with optional cascade delay - rebuilds banner wash/badge, footer border, and text colors."""
        if delay_ms > 0:
            await anyio.sleep(delay_ms / 1000)

        try:
            self.bgcolor = MD3Colors.get_surface(is_dark)

            # Re-resolve the accent FIRST — custom folders' steel accent has a
            # per-theme variant, and everything below (wash, badge, count pill)
            # is painted from it.
            self.brand_color = self._resolve_accent(is_dark)

            # Rebuild the banner wash + badge for the new theme, respecting
            # the current configured/unconfigured dimming state.
            self._apply_configured_state(is_dark)
            self._banner.bgcolor = MD3Colors.get_surface(is_dark)
            self._badge = self._build_brand_badge(is_dark)
            # badge_layer is the first control in the banner's Stack
            self._banner.content.controls[0].content = self._badge

            # Identity text colors
            self.title_text.color = MD3Colors.get_on_surface(is_dark)
            self.path_text.color = MD3Colors.get_on_surface_variant(is_dark)

            # Footer border + kebab icon color
            self._footer.border = ft.Border.only(top=ft.BorderSide(1, MD3Colors.get_divider(is_dark)))
            if hasattr(self, 'config_menu'):
                self.config_menu.icon_color = MD3Colors.get_on_surface_variant(is_dark)

            # Recolour the folder summary and footer. The trailing
            # self.update() flushes every change above too.
            self._update_folder_display()
        except Exception:
            pass  # Silent fail - component may have been garbage collected
