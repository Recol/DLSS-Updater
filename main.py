"""
DLSS Updater - Flet UI Entry Point
Async/await-based modern Material Design interface
"""

import sys
import os
import sysconfig

# Free-threaded Python 3.14 GIL configuration
# Note: PyInstaller spec file sets 'X gil=0' OPTION to force GIL disabled at bootloader level
# This env var is for child processes and documentation purposes
_is_free_threaded = bool(sysconfig.get_config_var('Py_GIL_DISABLED'))
if _is_free_threaded:
    # Set environment variable for child processes and to indicate intent
    os.environ['PYTHON_GIL'] = '0'
    # Suppress GIL re-enablement warnings from C extensions that haven't declared compatibility
    # This is defense-in-depth; the PyInstaller OPTION should handle most cases
    import warnings
    warnings.filterwarnings(
        "ignore",
        message=".*GIL has been enabled.*",
        category=RuntimeWarning
    )

# Pin OpenSSL's trust store to certifi's CA bundle, before ANY TLS happens.
#
# A frozen build otherwise relies entirely on the machine's own root store.
# Windows fetches missing roots on demand, so a fresh install that hasn't done
# that yet - or one behind TLS inspection - fails every HTTPS call with
# "unable to get local issuer certificate". That killed startup outright in
# issue #265, because flet_desktop downloads its client over urllib before the
# window exists, and it would equally break the DLL manifest, the update check
# and the Steam API.
#
# ssl.SSLContext.set_default_verify_paths() (reached from the default context
# every one of aiohttp/requests/urllib builds) honours SSL_CERT_FILE, so this
# one env var covers all of them. setdefault, so an explicit override still wins.
try:
    import certifi as _certifi

    os.environ.setdefault("SSL_CERT_FILE", _certifi.where())
    os.environ.setdefault("REQUESTS_CA_BUNDLE", _certifi.where())
except Exception:
    # Never let trust-store setup stop the app booting - the system store may
    # well be fine, and failing here would be worse than the problem.
    pass


import asyncio
import logging

import anyio
import flet as ft

# Core imports
from dlss_updater.logger import setup_logger
from dlss_updater.utils import check_dependencies, is_admin, run_as_admin  # Admin functions used on Windows only
from dlss_updater.platform_utils import IS_WINDOWS, IS_LINUX
from dlss_updater.ui_flet.views.main_view import MainView
from dlss_updater.task_registry import register_task


def _fast_loop_factory():
    """winloop (Windows) / uvloop (Linux) loop factory, or None for asyncio's.

    Passed to ``asyncio.run(..., loop_factory=...)``. This replaces
    ``winloop.install()`` / ``uvloop.install()``, which go through the event
    loop *policy* API - deprecated since Python 3.14 and removed in 3.16.
    Nothing in the app creates loops outside the main one (no new_event_loop()
    calls), so a factory for the main loop covers everything install() did.
    """
    try:
        if sys.platform == 'win32':
            import winloop
            return winloop.new_event_loop
        if sys.platform == 'linux':
            import uvloop
            return uvloop.new_event_loop
    except ImportError:
        pass  # not installed: use the default event loop
    return None


def _run_flet_app(main_coro_fn) -> None:
    """Equivalent of ``ft.run(main)`` that runs on the fast event loop.

    ``ft.run`` (flet 1.1.4, flet/app.py) only applies FLET_LOG_LEVEL, handles
    pyodide/ASGI export (neither applies to a desktop build) and coerces enum
    arguments we don't pass, then calls ``asyncio.run(run_async(...))``. So
    this replicates the logging step and calls ``ft.run_async`` directly with
    our loop factory. Anything unexpected about that shape falls back to
    ``ft.run`` rather than risk not starting.
    """
    loop_factory = _fast_loop_factory()
    run_async = getattr(ft, "run_async", None)
    if loop_factory is None or run_async is None:
        ft.run(main_coro_fn)
        return

    try:
        import flet.app as _flet_app

        configure_logging = getattr(_flet_app, "__configure_logging_from_env", None)
        if callable(configure_logging):
            configure_logging()
    except Exception:
        pass

    asyncio.run(run_async(main_coro_fn), loop_factory=loop_factory)


def ensure_flet_directories():
    """
    Ensure Flet framework directories exist before initialization.

    On Linux (especially Flatpak), Flet expects ~/.flet/bin to exist but may not
    be able to create it due to sandbox restrictions. We create it proactively
    to prevent FileNotFoundError during Flet initialization.

    See: https://github.com/Recol/DLSS-Updater/issues/122
         https://github.com/Recol/DLSS-Updater/issues/127
    """
    if IS_LINUX:
        from pathlib import Path
        flet_bin_dir = Path.home() / ".flet" / "bin"
        try:
            flet_bin_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            # Log but don't fail - Flet might still work
            import logging
            logging.getLogger("DLSSUpdater").warning(
                f"Could not create Flet directory {flet_bin_dir}: {e}"
            )


def _blend_hex(base: str, tint: str, alpha: float) -> str:
    """Alpha-blend an opaque ``tint`` color over ``base`` (both ``#RRGGBB``)
    and return an opaque ``#RRGGBB`` result.

    Used to precompute a single solid gradient stop rather than layering a
    translucent color over unknown content — the window background gradient
    has nothing beneath it, so its stops must be fully opaque.
    """
    b, t = base.lstrip("#"), tint.lstrip("#")
    br, bg_, bb = int(b[0:2], 16), int(b[2:4], 16), int(b[4:6], 16)
    tr, tg, tb = int(t[0:2], 16), int(t[2:4], 16), int(t[4:6], 16)
    r = round(tr * alpha + br * (1 - alpha))
    g = round(tg * alpha + bg_ * (1 - alpha))
    bl = round(tb * alpha + bb * (1 - alpha))
    return f"#{r:02X}{g:02X}{bl:02X}"


def _build_window_decoration(is_dark: bool) -> ft.BoxDecoration:
    """Very subtle static vertical wash for the window background.

    Themed surface at the top fading to the same surface faintly tinted with
    the brand PRIMARY color at the bottom. Static only (no animation) — a
    single precomputed gradient, near-zero perf cost, restrained well below
    content-level hero washes (see hero_surface.WASH_OPACITY_DARK/LIGHT).
    """
    from dlss_updater.ui_flet.theme.colors import MD3Colors

    base = MD3Colors.get_background(is_dark)
    tint_alpha = 0.04 if is_dark else 0.03
    bottom = _blend_hex(base, MD3Colors.PRIMARY, tint_alpha)
    return ft.BoxDecoration(
        gradient=ft.LinearGradient(
            begin=ft.Alignment.TOP_CENTER,
            end=ft.Alignment.BOTTOM_CENTER,
            colors=[base, bottom],
        )
    )


def _detect_initial_theme() -> bool:
    """
    Load theme preference from config or default to dark.

    Note: OS theme detection (darkdetect) was removed due to blocking calls
    that caused GUI freezes on Linux Flatpak/Wayland and Windows with AV software.
    See: https://github.com/Recol/DLSS-Updater/issues/XXX

    Returns:
        True if dark mode should be used, False for light mode
    """
    try:
        from dlss_updater.config import config_manager

        # Load saved theme preference (user override or previous selection)
        theme_pref = config_manager.get("Appearance", "theme", fallback="dark")
        return theme_pref == "dark"

    except Exception:
        return True  # Default to dark on any error


async def main(page: ft.Page):
    """
    Main async entry point for the Flet application

    Args:
        page: The Flet page instance
    """
    # Configure page
    page.title = "DLSS Updater"
    # Minimum size keeps the launcher action bar, two-column responsive grids,
    # and the floating pill from clipping/wrapping at narrow widths.
    page.window.min_width = 820
    page.window.min_height = 560
    page.padding = 0
    page.spacing = 0

    # Restore saved window state (position, size, maximized)
    from dlss_updater.config import config_manager
    _saved_window = config_manager.get_window_state()
    page.window.width = max(_saved_window["width"], 820)
    page.window.height = max(_saved_window["height"], 560)
    if _saved_window["top"] is not None and _saved_window["left"] is not None:
        page.window.top = _saved_window["top"]
        page.window.left = _saved_window["left"]
    if _saved_window["maximized"]:
        page.window.maximized = True

    # Detect initial theme (OS preference or user override)
    is_dark = _detect_initial_theme()

    # Set theme based on detection
    page.theme_mode = ft.ThemeMode.DARK if is_dark else ft.ThemeMode.LIGHT
    # Read the canvas colour from the palette rather than duplicating hexes -
    # these literals silently went stale when the dark surface ladder was
    # re-based, and a mismatch flashes the old colour before ThemeManager
    # overwrites it on first toggle.
    from dlss_updater.ui_flet.theme.colors import MD3Colors as _MD3Colors
    page.bgcolor = _MD3Colors.get_background(is_dark)
    page.decoration = _build_window_decoration(is_dark)

    # Material 3 themes (light + dark) built from the shared helper so the
    # seed color and slim auto-hiding scrollbars stay in sync with live toggles.
    from dlss_updater.ui_flet.theme.colors import build_page_theme
    page.theme = build_page_theme(is_dark=False)
    page.dark_theme = build_page_theme(is_dark=True)

    # Get logger instance
    logger = logging.getLogger("DLSSUpdater")
    logger.info("DLSS Updater (Flet) starting...")

    # Create startup loading overlay with theme-aware colors
    from dlss_updater.ui_flet.theme.colors import MD3Colors
    startup_overlay = ft.Container(
        content=ft.Column(
            controls=[
                ft.ProgressRing(color=MD3Colors.get_primary(is_dark), width=50, height=50),
                ft.Text("Loading...", size=16, color=MD3Colors.get_on_surface(is_dark)),
            ],
            alignment=ft.MainAxisAlignment.CENTER,
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            spacing=20,
        ),
        expand=True,
        alignment=ft.Alignment.CENTER,
        bgcolor=MD3Colors.get_background(is_dark),
    )
    page.add(startup_overlay)
    page.update()

    # Initialize whitelist in background (non-blocking)
    async def init_whitelist():
        """Initialize whitelist asynchronously"""
        try:
            from dlss_updater.whitelist import initialize_whitelist
            await initialize_whitelist()
        except anyio.get_cancelled_exc_class():
            logger.info("Whitelist initialization cancelled")
            raise
        except Exception as e:
            logger.warning(f"Failed to initialize whitelist: {e}")
            # Non-critical, continue without whitelist

    # Run database and DLL cache initialization in parallel
    async def init_database():
        """Initialize database asynchronously"""
        try:
            from dlss_updater.database import db_manager
            logger.info("Initializing database...")
            await db_manager.initialize()
            logger.info("Database initialized successfully")

            # Run cleanup operations in parallel
            results: list[int | None] = [None, None]
            errors: list[Exception | None] = [None, None]

            async def _run(i, coro):
                try:
                    results[i] = await coro
                except Exception as e:
                    errors[i] = e

            async with anyio.create_task_group() as tg:
                tg.start_soon(_run, 0, db_manager.cleanup_duplicate_backups())
                tg.start_soon(_run, 1, db_manager.cleanup_duplicate_games())

            for i in range(2):
                task_name = "backup" if i == 0 else "game"
                if errors[i] is not None:
                    logger.warning(f"Cleanup task {i} failed: {errors[i]}")
                elif results[i] and results[i] > 0:
                    logger.info(f"Cleaned up {results[i]} duplicate {task_name} entries on startup")

        except Exception as e:
            logger.error(f"Failed to initialize database: {e}", exc_info=True)
            # Continue without database - app should still work

    async def init_dll_cache():
        """Initialize DLL cache asynchronously with progress notification"""
        snackbar = main_view.get_dll_cache_snackbar()

        try:
            from dlss_updater.dll_repository import initialize_dll_cache_async

            await snackbar.show_initializing()
            logger.info("Initializing DLL cache (async)...")

            async def on_progress(current, total, message):
                await snackbar.update_progress(current, total, message)

            await initialize_dll_cache_async(progress_callback=on_progress)

            logger.info("DLL cache initialized successfully")
            await snackbar.show_complete()

            # Only now does LATEST_DLL_VERSIONS hold the real cached-DLL
            # versions rather than config.py's fallbacks, so every surface that
            # compares against "latest" has to be re-derived - the hub's
            # "N need updates" pill and CTA were computed at startup.
            await main_view.refresh_after_dll_cache_ready()

        except anyio.get_cancelled_exc_class():
            logger.info("DLL cache initialization cancelled")
            raise
        except Exception as e:
            logger.error(f"Failed to initialize DLL cache: {e}", exc_info=True)
            await snackbar.show_error(f"Cache init failed: {str(e)[:40]}")

    async def update_steam_list():
        """Update Steam app list in background"""
        try:
            from dlss_updater.steam_integration import update_steam_app_list_if_needed
            await update_steam_app_list_if_needed()
        except anyio.get_cancelled_exc_class():
            logger.info("Steam list update cancelled")
            raise
        except Exception as e:
            logger.warning(f"Failed to update Steam app list: {e}")
            # Non-critical, continue

    # Initialize database first (fast operation, needed before UI)
    await init_database()

    # Clear startup overlay and show main UI
    page.controls.clear()
    page.update()

    # Create and add main view (show UI immediately)
    main_view = MainView(page, logger)
    await main_view.initialize()

    # Add to page
    page.add(main_view)
    page.update()

    # Register shutdown handler for graceful cleanup
    # IMPORTANT: Use prevent_close + on_event + destroy pattern for proper process termination
    # page.on_close alone does NOT terminate the Flet/Flutter subprocess, leaving the app running
    # See: https://flet.dev/docs/controls/page/#app-exit-confirmation
    _shutdown_in_progress = False

    # --- Window state persistence (debounced save on resize/move) ---
    _window_save_task: asyncio.Task | None = None

    def _save_window_state_now():
        """Capture current window geometry and persist to config (sync)."""
        if page.window.maximized:
            # Only persist the maximized flag; keep the last normal geometry
            # so restoring from maximized lands at the previous size/position.
            try:
                prev = config_manager.get_window_state()
                config_manager.save_window_state(
                    width=prev["width"],
                    height=prev["height"],
                    top=prev["top"],
                    left=prev["left"],
                    maximized=True,
                )
            except Exception:
                pass
            return

        try:
            config_manager.save_window_state(
                width=page.window.width or 900,
                height=page.window.height or 700,
                top=page.window.top,
                left=page.window.left,
                maximized=False,
            )
        except Exception as ex:
            logger.debug(f"Failed to save window state: {ex}")

    async def _debounced_window_save():
        """Save window state after 300ms of no further changes."""
        await anyio.sleep(0.3)
        _save_window_state_now()

    def _schedule_window_save():
        """Schedule a debounced save of window state."""
        nonlocal _window_save_task
        if _window_save_task and not _window_save_task.done():
            _window_save_task.cancel()
        _window_save_task = register_task(
            asyncio.create_task(_debounced_window_save()),
            "window_state_save"
        )

    async def handle_window_event(e: ft.WindowEvent):
        """Handle window events: close requests and state persistence."""
        nonlocal _shutdown_in_progress
        if e.type == ft.WindowEventType.CLOSE:
            if _shutdown_in_progress:
                return  # Already shutting down, avoid double-shutdown
            _shutdown_in_progress = True

            # Save final window state immediately before shutdown
            _save_window_state_now()

            # Show shutdown progress dialog for visual feedback
            from dlss_updater.ui_flet.dialogs.shutdown_progress_dialog import ShutdownProgressDialog
            progress_dialog = ShutdownProgressDialog(page, logger)

            try:
                progress_dialog.show()

                # Run cleanup with progress callback
                await main_view.shutdown(progress_callback=progress_dialog.update_step)

                # Show completion state briefly
                progress_dialog.show_complete()

            except Exception as ex:
                logger.error(f"Shutdown error: {ex}")
            finally:
                # Close dialog before destroying window
                try:
                    progress_dialog.close()
                except Exception:
                    pass

                # CRITICAL: Destroy window to terminate the Flet/Flutter process
                try:
                    await page.window.destroy()
                except Exception:
                    # Force exit if destroy fails
                    import os
                    os._exit(0)

        elif e.type in (
            ft.WindowEventType.RESIZED,
            ft.WindowEventType.MOVED,
        ):
            _schedule_window_save()

        elif e.type in (
            ft.WindowEventType.MAXIMIZE,
            ft.WindowEventType.UNMAXIMIZE,
        ):
            # Save maximized state immediately (no debounce needed)
            _save_window_state_now()

    page.window.prevent_close = True
    page.window.on_event = handle_window_event

    # Debounced resize handler for high-DPI display optimization
    # Prevents excessive layout recalculations during rapid window resizing
    # while maintaining responsive behavior for different screen sizes
    _resize_task: asyncio.Task | None = None
    _resize_debounce_ms = 100  # Wait 100ms after last resize before updating

    async def _debounced_resize_update():
        """Perform actual resize update after debounce delay."""
        await anyio.sleep(_resize_debounce_ms / 1000)
        # ResponsiveRow handles layout automatically, just trigger update
        if page and hasattr(page, 'update'):
            try:
                page.update()
            except Exception:
                pass  # Page may be closing

    # Capture whatever is already bound before replacing it: HubView installs
    # its own on_resize during MainView construction (above) to re-flow the hub
    # at small window sizes, and on_resize is a single slot.
    _prev_on_resize = getattr(page, "on_resize", None)

    def on_page_resized(e):
        """Debounced resize handler - prevents excessive updates during rapid resizing."""
        nonlocal _resize_task
        # Cancel any pending resize update
        if _resize_task and not _resize_task.done():
            _resize_task.cancel()
        # Schedule new debounced update - register for proper shutdown
        _resize_task = register_task(
            asyncio.create_task(_debounced_resize_update()),
            "resize_debounce"
        )

        if _prev_on_resize is not None and _prev_on_resize is not on_page_resized:
            try:
                _prev_on_resize(e)
            except Exception as resize_error:
                logger.debug(f"Chained on_resize handler failed: {resize_error}")

    # page.on_resize, NOT page.on_resized: Flet 0.86's Page has no on_resized
    # field, and Flet controls accept arbitrary attribute writes silently - so
    # the old spelling bound a handler that could never fire. This debounce had
    # been dead since it was written.
    page.on_resize = on_page_resized

    logger.info("UI initialized successfully")

    # Now initialize DLL cache, whitelist, and Steam list in background (after UI is visible)
    # This allows the user to see the app immediately while heavy init happens
    # Register tasks for graceful shutdown cancellation
    register_task(asyncio.create_task(init_whitelist()), "init_whitelist")
    register_task(asyncio.create_task(init_dll_cache()), "init_dll_cache")
    register_task(asyncio.create_task(update_steam_list()), "update_steam_list")


def check_prerequisites():
    """Check dependencies and admin privileges before launching UI"""
    logger = setup_logger()

    # Check dependencies
    logger.info("Checking dependencies...")
    if not check_dependencies():
        logger.error("Dependency check failed")
        sys.exit(1)

    # Check admin privileges - Windows requires elevation for writing to game directories
    if IS_WINDOWS:
        if not is_admin():
            logger.warning("Application requires administrator privileges")
            logger.info("Attempting to restart with admin rights...")
            run_as_admin()
            sys.exit(0)
        logger.info("Admin privileges confirmed")
    # Linux: No elevation needed - Flatpak sandboxing handles filesystem permissions

    # DLL cache initialization is now done asynchronously after UI loads
    # to avoid blocking the window from appearing
    logger.info("DLL cache will be initialized after UI loads...")

    return logger


if __name__ == "__main__":
    # Check prerequisites before launching UI
    check_prerequisites()

    # Ensure Flet directories exist (Linux Flatpak fix for Issues #122 & #127)
    ensure_flet_directories()

    # Workaround for Flet bug: is_linux_server() only checks DISPLAY, not WAYLAND_DISPLAY
    # On Wayland-only sessions (e.g., Fedora/Nobara), DISPLAY is not set, causing Flet
    # to incorrectly detect a "headless server" and force web server mode on port 8000
    # See: https://github.com/Recol/DLSS-Updater/issues/122
    import os
    if sys.platform == 'linux':
        if os.environ.get('WAYLAND_DISPLAY') and not os.environ.get('DISPLAY'):
            os.environ['DISPLAY'] = ':0'  # Prevent Flet's web server fallback

    # Taskbar/window identity for the Flet client window (Windows AUMID +
    # relaunch pin target, Linux WM_CLASS/app_id). flet_desktop reads these
    # from the environment when it spawns the client, so this must run before
    # ft.run(). See dlss_updater/desktop_identity.py.
    from dlss_updater.desktop_identity import configure_desktop_identity
    configure_desktop_identity()

    # Launch Flet app with async main on winloop/uvloop (see _run_flet_app)
    #
    # Anything that escapes here happened before or during UI startup, so there
    # is no window to report it in and a windowed build has nowhere to print a
    # traceback - the user just sees nothing happen. Issue #265 surfaced this:
    # the Flet client download failed on a fresh machine and the app died
    # silently. Log it, then say so in a dialog the user can actually read.
    try:
        _run_flet_app(main)
    except Exception as startup_error:
        # setup_logger() has already run in check_prerequisites(), so this
        # resolves to the configured logger. Fetched here rather than relying
        # on a module-level name, because main.py has none - every `logger` in
        # this file is a local.
        _startup_logger = logging.getLogger("DLSSUpdater")
        _startup_logger.critical(f"Startup failed: {startup_error}", exc_info=True)

        if IS_WINDOWS:
            try:
                import ctypes as _ctypes
                from dlss_updater.logger import get_log_file_path

                _ctypes.windll.user32.MessageBoxW(
                    None,
                    "DLSS Updater could not start.\n\n"
                    f"{type(startup_error).__name__}: {startup_error}\n\n"
                    "The full error has been written to:\n"
                    f"{get_log_file_path()}\n\n"
                    "If this persists, please open an issue at\n"
                    "https://github.com/Recol/DLSS-Updater/issues",
                    "DLSS Updater - startup failed",
                    0x10,  # MB_ICONERROR
                )
            except Exception:
                # A failure to *report* the failure must not replace the real
                # traceback with a less useful one.
                pass
        raise
