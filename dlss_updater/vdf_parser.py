"""
High-Performance VDF Parser for Steam Manifest Files

Parses Steam's VDF (Valve Data Format) files used in:
- libraryfolders.vdf: Steam library locations
- appmanifest_*.acf: Installed game metadata

Uses pre-compiled regex for O(1) key-value extraction. Files are small and read
synchronously; the async entry points push that work onto the shared
``thread_io`` limiter - one worker-thread hop per ad-hoc file, and one per Steam
LIBRARY (not per manifest) for enumeration.
"""

import os
import re
from pathlib import Path
from typing import Any

import anyio

from dlss_updater.concurrency_limiters import thread_io
from dlss_updater.logger import setup_logger

logger = setup_logger()

# Windows filesystems match names case-insensitively, so `common/<installdir>`
# exists there whatever casing the manifest uses.
_CASE_INSENSITIVE_FS = os.name == 'nt'


class VDFParser:
    """
    Lightweight VDF parser for Steam manifest files.

    VDF format is a simple key-value structure with nested blocks:
    "key"    "value"
    "block"
    {
        "nested_key"    "nested_value"
    }
    """

    # Pre-compiled regex patterns for O(1) matching per line
    _KV_PATTERN = re.compile(r'"([^"]+)"\s+"([^"]*)"')
    _BLOCK_START = re.compile(r'"([^"]+)"\s*$')

    @classmethod
    async def parse_file(cls, file_path: Path, encoding: str = 'utf-8') -> dict[str, Any]:
        """
        Parse a VDF file and return its contents as a nested dictionary.

        The read + parse runs on a ``thread_io`` worker.

        Args:
            file_path: Path to the VDF file
            encoding: File encoding (default utf-8)

        Returns:
            Parsed VDF data as nested dict
        """
        def _read() -> dict[str, Any]:
            try:
                content = Path(file_path).read_text(encoding=encoding, errors='ignore')
                return cls._parse_vdf_content(content)
            except Exception as e:
                logger.error(f"Error parsing VDF file {file_path}: {e}")
                return {}

        return await anyio.to_thread.run_sync(_read, limiter=thread_io)

    @classmethod
    def parse_file_sync(cls, file_path: Path, encoding: str = 'utf-8') -> dict[str, Any]:
        """Synchronous sibling of :meth:`parse_file`.

        For callers that run inside a ThreadPoolExecutor / synchronous batch path
        (e.g. ``exe_resolver._resolve_game_exe_sync``) where awaiting is not
        possible. Error-tolerant: a missing/malformed file yields ``{}`` rather
        than raising, matching :meth:`parse_file`.

        Args:
            file_path: Path to the VDF/ACF file
            encoding: File encoding (default utf-8)

        Returns:
            Parsed VDF data as a nested dict (``{}`` on any error)
        """
        try:
            content = Path(file_path).read_text(encoding=encoding, errors='ignore')
            return cls._parse_vdf_content(content)
        except Exception as e:
            logger.debug(f"Error parsing VDF file {file_path}: {e}")
            return {}

    @classmethod
    def _parse_vdf_content(cls, content: str) -> dict[str, Any]:
        """
        Parse VDF content string into nested dictionary.

        Uses a simple stack-based parser for nested blocks.
        """
        result = {}
        stack = [result]
        current_key = None

        for line in content.splitlines():
            line = line.strip()

            if not line or line.startswith('//'):
                continue

            # Check for key-value pair
            kv_match = cls._KV_PATTERN.match(line)
            if kv_match:
                key, value = kv_match.groups()
                stack[-1][key] = value
                continue

            # Check for block start (key followed by {)
            block_match = cls._BLOCK_START.match(line)
            if block_match:
                current_key = block_match.group(1)
                continue

            # Opening brace - start new nested dict
            if line == '{' and current_key:
                new_block = {}
                stack[-1][current_key] = new_block
                stack.append(new_block)
                current_key = None
                continue

            # Closing brace - pop stack
            if line == '}':
                if len(stack) > 1:
                    stack.pop()
                continue

        return result

    # ------------------------------------------------------------------
    # libraryfolders.vdf
    # ------------------------------------------------------------------

    @staticmethod
    def _library_folders_from_data(data: dict[str, Any]) -> list[Path]:
        """Existing ``steamapps`` dirs named by parsed libraryfolders.vdf data.

        Does ``exists()`` probes - call on a worker thread.
        """
        # libraryfolders.vdf structure:
        # "libraryfolders"
        # {
        #     "0" { "path" "C:\\Program Files (x86)\\Steam" ... }
        #     "1" { "path" "D:\\SteamLibrary" ... }
        # }
        libraries: list[Path] = []
        library_data = data.get('libraryfolders', data)

        for key, value in library_data.items():
            if isinstance(value, dict) and 'path' in value:
                lib_path = Path(value['path']) / 'steamapps'
                if lib_path.exists():
                    libraries.append(lib_path)
                    logger.debug(f"Found Steam library: {lib_path}")
            elif key == 'path' and isinstance(value, str):
                # Handle older VDF format
                lib_path = Path(value) / 'steamapps'
                if lib_path.exists():
                    libraries.append(lib_path)
                    logger.debug(f"Found Steam library (legacy format): {lib_path}")
        return libraries

    @classmethod
    def parse_library_folders_sync(cls, vdf_path: Path) -> list[Path]:
        """Synchronous :meth:`parse_library_folders` (run on a worker thread)."""
        libraries: list[Path] = []
        try:
            content = Path(vdf_path).read_text(encoding='utf-8', errors='ignore')
            libraries = cls._library_folders_from_data(cls._parse_vdf_content(content))
            logger.info(f"Found {len(libraries)} Steam library folders")
        except Exception as e:
            logger.error(f"Error parsing libraryfolders.vdf: {e}")
        return libraries

    @classmethod
    async def parse_library_folders(cls, vdf_path: Path) -> list[Path]:
        """
        Parse libraryfolders.vdf to extract all Steam library paths.

        Args:
            vdf_path: Path to libraryfolders.vdf

        Returns:
            List of steamapps directories
        """
        return await anyio.to_thread.run_sync(
            cls.parse_library_folders_sync, vdf_path, limiter=thread_io
        )

    @classmethod
    def library_roots_sync(cls, vdf_path: Path) -> list[Path]:
        """Every library ROOT the file lists, whether or not it exists right now.

        Unlike :meth:`parse_library_folders_sync` nothing is dropped, so an
        unplugged drive can be reported as unavailable. A missing or malformed
        file yields ``[]``.
        """
        data = cls.parse_file_sync(vdf_path)
        roots: list[Path] = []
        for key, value in data.get('libraryfolders', data.get('LibraryFolders', data)).items():
            if isinstance(value, dict):
                value = value.get('path')
            elif not key.isdigit():
                continue  # old format: "1" "D:\\SteamLibrary" beside stats keys
            if isinstance(value, str) and value:
                roots.append(Path(value.replace('\\\\', '\\')))
        return roots

    # ------------------------------------------------------------------
    # appmanifest_*.acf
    # ------------------------------------------------------------------

    @staticmethod
    def _appmanifest_fields(data: dict[str, Any]) -> dict[str, str] | None:
        # appmanifest structure:
        # "AppState"
        # {
        #     "appid"    "123456"
        #     "name"     "Game Name"
        #     "installdir"    "GameFolder"
        #     ...
        # }
        app_state = data.get('AppState', data)

        appid = app_state.get('appid')
        name = app_state.get('name')
        installdir = app_state.get('installdir')

        if installdir:
            return {
                'appid': appid,
                'name': name or f"App {appid}",
                'installdir': installdir
            }
        return None

    @classmethod
    def parse_appmanifest_sync(cls, acf_path: Path) -> dict[str, str] | None:
        """Synchronous :meth:`parse_appmanifest` (run on a worker thread).

        Returns None for an unreadable/malformed manifest or one with no
        ``installdir``.
        """
        try:
            content = Path(acf_path).read_text(encoding='utf-8', errors='ignore')
            return cls._appmanifest_fields(cls._parse_vdf_content(content))
        except Exception as e:
            logger.debug(f"Error parsing appmanifest {acf_path}: {e}")
            return None

    @classmethod
    async def parse_appmanifest(cls, acf_path: Path) -> dict[str, str] | None:
        """
        Parse appmanifest_*.acf to extract game metadata.

        Args:
            acf_path: Path to appmanifest_*.acf file

        Returns:
            Dict with appid, name, installdir, or None if parsing fails
        """
        return await anyio.to_thread.run_sync(
            cls.parse_appmanifest_sync, acf_path, limiter=thread_io
        )

    @staticmethod
    def _manifest_files_sync(steamapps_dir: Path) -> list[Path]:
        try:
            return sorted(steamapps_dir.glob('appmanifest_*.acf'))
        except OSError as e:
            logger.debug(f"Cannot list manifests in {steamapps_dir}: {e}")
            return []

    @classmethod
    def enumerate_library_sync(cls, steamapps_dir: Path) -> list[dict[str, Any]]:
        """Read + parse every appmanifest in one ``steamapps`` dir (synchronous).

        One worker thread handles a whole library: the manifests are ~1KB each,
        so a thread hop (or aiofiles round trip) per file cost far more than the
        read itself. Only games whose ``common/<installdir>`` exists are
        returned, answered from ONE scandir of ``common`` rather than an
        ``exists()`` probe per manifest.
        """
        library_games: list[dict[str, Any]] = []
        manifest_files = cls._manifest_files_sync(steamapps_dir)
        if not manifest_files:
            return library_games

        common_dir = steamapps_dir / 'common'
        try:
            with os.scandir(common_dir) as entries:
                installed = {
                    entry.name.lower() if _CASE_INSENSITIVE_FS else entry.name
                    for entry in entries
                }
        except OSError:
            installed = set()

        for manifest_path in manifest_files:
            game_data = cls.parse_appmanifest_sync(manifest_path)
            if not game_data or not game_data.get('installdir'):
                continue
            installdir = game_data['installdir']
            probe = installdir.lower() if _CASE_INSENSITIVE_FS else installdir
            if probe not in installed:
                # A plain name missing from the listing is not installed. Only
                # an unusual nested installdir (contains a separator) needs a
                # real probe - the old per-manifest exists() check.
                is_nested = '/' in installdir or os.sep in installdir
                if not is_nested or not (common_dir / installdir).exists():
                    continue
            try:
                app_id = int(game_data['appid']) if game_data.get('appid') else None
            except (TypeError, ValueError):
                app_id = None
            library_games.append({
                'app_id': app_id,
                'name': game_data['name'],
                'path': common_dir / installdir,
                'steamapps_dir': steamapps_dir,
            })
        return library_games

    @classmethod
    def build_installdir_map_sync(cls, steamapps_dir: Path) -> dict[str, int]:
        """``{installdir.lower(): app_id}`` for every manifest in ``steamapps_dir``.

        The app ID comes from the manifest FILENAME (``appmanifest_<id>.acf``),
        matching the historical per-game lookup. When two manifests name the
        same install dir the first in sorted filename order wins.
        Synchronous - run on a worker thread.
        """
        mapping: dict[str, int] = {}
        for manifest_path in cls._manifest_files_sync(steamapps_dir):
            try:
                app_id = int(manifest_path.stem.split('_')[1])
            except (IndexError, ValueError):
                continue
            game_data = cls.parse_appmanifest_sync(manifest_path)
            if not game_data:
                continue
            install_dir = (game_data.get('installdir') or '').lower()
            if install_dir:
                mapping.setdefault(install_dir, app_id)
        return mapping

    @classmethod
    def steamapps_dirs_sync(cls, steam_path: Path) -> list[Path]:
        """Every existing ``steamapps`` dir for a Steam install (synchronous)."""
        library_folders_vdf = steam_path / 'steamapps' / 'libraryfolders.vdf'
        if library_folders_vdf.exists():
            return cls.parse_library_folders_sync(library_folders_vdf)
        # Fallback to default location
        default_steamapps = steam_path / 'steamapps'
        return [default_steamapps] if default_steamapps.exists() else []

    @classmethod
    async def enumerate_steam_games(cls, steam_path: Path) -> list[dict[str, Any]]:
        """
        Enumerate all installed Steam games using appmanifest files.

        This is MUCH faster than walking entire library directories because:
        - Only parses small manifest files (not entire directory trees)
        - O(n) where n = installed games, not total files
        - Libraries are processed in parallel, one worker thread each

        Args:
            steam_path: Steam installation path (e.g., C:\\Program Files (x86)\\Steam)

        Returns:
            List of game dicts with: app_id, name, path, steamapps_dir
        """
        steamapps_dirs = await anyio.to_thread.run_sync(
            cls.steamapps_dirs_sync, Path(steam_path), limiter=thread_io
        )
        return await cls.enumerate_libraries(steamapps_dirs)

    @classmethod
    async def enumerate_libraries(cls, steamapps_dirs: list[Path]) -> list[dict[str, Any]]:
        """:meth:`enumerate_steam_games` for an explicit list of ``steamapps`` dirs."""
        games: list[dict[str, Any]] = []

        if not steamapps_dirs:
            logger.warning("No Steam library folders found")
            return games

        library_results: list[list[dict[str, Any]] | None] = [None] * len(steamapps_dirs)

        async def _run_library(i: int, lib: Path) -> None:
            try:
                library_results[i] = await anyio.to_thread.run_sync(
                    cls.enumerate_library_sync, lib, limiter=thread_io
                )
            except Exception as e:
                logger.debug(f"Error enumerating Steam library {lib}: {e}")

        async with anyio.create_task_group() as tg:
            for i, lib in enumerate(steamapps_dirs):
                tg.start_soon(_run_library, i, lib)

        for result in library_results:
            if result:
                games.extend(result)

        logger.info(f"Enumerated {len(games)} installed Steam games via appmanifest files")
        return games
