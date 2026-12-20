"""
msgspec-based data models for type-safe, high-performance serialization.
All application data structures use msgspec.Struct for validation and speed.

This module provides:
- Custom datetime encoder/decoder hooks for msgspec
- All data models as msgspec.Struct definitions
- Convenience functions for JSON encoding/decoding
- Type-safe, validated data structures throughout the application

Performance benefits:
- 5-10x faster JSON serialization vs standard library
- Runtime validation of all data structures
- Better IDE support with type hints
- Reduced memory usage for large datasets
"""

import threading

import msgspec
from enum import StrEnum

# =============================================================================
# Constants
# =============================================================================

# Maximum number of paths (sub-folders) allowed per launcher
MAX_PATHS_PER_LAUNCHER = 5
from datetime import datetime


# =============================================================================
# Custom Encoder/Decoder Hooks
# =============================================================================

def datetime_enc_hook(obj):
    """
    Custom encoder hook for datetime objects.
    Converts datetime to ISO 8601 string format.
    """
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise NotImplementedError(f"Cannot encode {type(obj)}")


def datetime_dec_hook(type, obj):
    """
    Custom decoder hook for datetime objects.
    Converts ISO 8601 string back to datetime.
    """
    if type is datetime:
        return datetime.fromisoformat(obj)
    raise NotImplementedError(f"Cannot decode {type}")


# =============================================================================
# Global Encoders/Decoders
# =============================================================================

# Create encoders/decoders with custom hooks for datetime handling
json_encoder = msgspec.json.Encoder(enc_hook=datetime_enc_hook)
json_decoder = msgspec.json.Decoder(dec_hook=datetime_dec_hook)

# Per-type typed decoder cache. msgspec's guidance is to build a Decoder once
# and reuse it (construction is relatively expensive; decode() is hot). Guarded
# by a lock instead of functools.lru_cache because module-level mutable state
# must be explicitly synchronized under free-threaded Python 3.14.
_typed_decoder_cache: dict[type, "msgspec.json.Decoder"] = {}
_typed_decoder_cache_lock = threading.Lock()


def _get_typed_decoder(type_) -> "msgspec.json.Decoder":
    """Return a cached typed JSON decoder for ``type_`` (created on first use).

    Fast path is a lock-free ``dict.get``: single dict reads/writes are atomic
    on the free-threaded build too, and entries are only ever added, never
    replaced. The lock is taken only on a miss, so two threads cannot build
    and publish different decoders for the same type.
    """
    decoder = _typed_decoder_cache.get(type_)
    if decoder is not None:
        return decoder
    with _typed_decoder_cache_lock:
        decoder = _typed_decoder_cache.get(type_)
        if decoder is None:
            decoder = msgspec.json.Decoder(type_, dec_hook=datetime_dec_hook)
            _typed_decoder_cache[type_] = decoder
        return decoder


# =============================================================================
# Convenience Functions
# =============================================================================

def encode_json(obj) -> bytes:
    """
    Encode object to JSON bytes using msgspec.

    Args:
        obj: Any msgspec.Struct or serializable object

    Returns:
        JSON as bytes

    Example:
        >>> cache = ScanCacheData(scan_results={}, timestamp="2025-01-01T12:00:00")
        >>> json_bytes = encode_json(cache)
    """
    return json_encoder.encode(obj)


def decode_json(data: bytes, type=None):
    """
    Decode JSON bytes to object using msgspec.

    Args:
        data: JSON as bytes
        type: Optional msgspec.Struct type for validation

    Returns:
        Decoded object (validated if type provided)

    Example:
        >>> data = b'{"scan_results": {}, "timestamp": "2025-01-01T12:00:00"}'
        >>> cache = decode_json(data, type=ScanCacheData)
    """
    if type:
        return _get_typed_decoder(type).decode(data)
    return json_decoder.decode(data)


def format_json(data: bytes, indent: int = 2) -> bytes:
    """
    Format JSON with indentation for pretty-printing.

    Args:
        data: JSON as bytes
        indent: Number of spaces per indentation level

    Returns:
        Formatted JSON as bytes

    Example:
        >>> formatted = format_json(encode_json(cache), indent=2)
    """
    return msgspec.json.format(data, indent=indent)


# =============================================================================
# Cache & Runtime Structures (Phase 2)
# =============================================================================

class ScanCacheData(msgspec.Struct):
    """
    Scan results cache for persistence across app restarts.

    Stores the mapping of launcher names to lists of DLL paths found during scan.
    Includes timestamp to track when the scan was performed.
    """
    scan_results: dict[str, list[str]]  # launcher -> DLL paths
    timestamp: str  # ISO format datetime string

    def __post_init__(self):
        """Validate timestamp format on instantiation"""
        try:
            datetime.fromisoformat(self.timestamp)
        except ValueError as e:
            raise ValueError(f"Invalid timestamp format: {self.timestamp}") from e


class UpdateProgress(msgspec.Struct):
    """
    Progress information for update operations.

    Used for UI progress updates during scan/update operations.
    """
    current: int
    total: int
    message: str
    percentage: int

    def __post_init__(self):
        """Validate percentage range"""
        if not 0 <= self.percentage <= 100:
            raise ValueError(f"Percentage must be 0-100, got {self.percentage}")


class UpdateResult(msgspec.Struct):
    """
    Results from update operation.

    Contains summary of what was updated, skipped, and any errors encountered.
    """
    updated_games: list[str]
    skipped_games: list[str]
    errors: list[dict[str, str]]
    backup_created: bool
    total_processed: int


# =============================================================================
# Database Models (Phase 3)
# =============================================================================

class Game(msgspec.Struct):
    """
    Game database model.

    Represents a game discovered during scanning with metadata.
    """
    id: int
    name: str
    path: str
    launcher: str
    steam_app_id: int | None = None
    last_scanned: datetime = msgspec.field(default_factory=datetime.now)
    created_at: datetime = msgspec.field(default_factory=datetime.now)
    resolution_source: str | None = None  # 'manifest', 'api', 'store_search', 'fts5'
    # User-set manual resolution (issue #202). These are NEVER touched by the
    # scanner/upsert, so they survive rescans and keep the folder-derived `name`
    # intact as the merge/backup/history key. A non-NULL override_steam_app_id
    # marks the game as manually resolved and excludes it from the GLOBAL updater.
    override_steam_app_id: int | None = None
    display_name_override: str | None = None

    @property
    def effective_steam_app_id(self) -> int | None:
        """App ID used for image + identity: manual override wins over scanned."""
        return self.override_steam_app_id or self.steam_app_id

    @property
    def display_name(self) -> str:
        """Display title: manual override wins over folder-derived name."""
        return self.display_name_override or self.name

    @property
    def is_manually_resolved(self) -> bool:
        """True when the user has linked this game to a Steam entry."""
        return self.override_steam_app_id is not None


class MergedGame(msgspec.Struct):
    """
    Merged game model for UI display.

    Represents multiple game installations merged into a single UI entry.
    Used when the same game is installed in multiple locations (e.g., different drives).
    """
    primary_game: Game  # First game found (for name, steam_app_id, etc.)
    all_game_ids: list[int]  # All game.id values that were merged
    all_paths: list[str]  # All installation paths
    is_ignored: bool = False  # Set during card creation from ignored_game_ids set


class GameDLL(msgspec.Struct):
    """
    Game DLL database model.

    Represents a specific DLL file found in a game.
    """
    id: int
    game_id: int
    dll_type: str
    dll_filename: str
    dll_path: str
    current_version: str | None = None
    detected_at: datetime = msgspec.field(default_factory=datetime.now)


class DLLBackup(msgspec.Struct):
    """
    DLL backup database model.

    Represents a backup of a DLL file for restore capability.
    """
    id: int
    game_dll_id: int
    game_name: str
    dll_filename: str
    backup_path: str
    backup_size: int
    original_version: str | None = None
    backup_created_at: datetime = msgspec.field(default_factory=datetime.now)
    is_active: bool = True
    # True when the updater CREATED this DLL rather than replacing one. There is
    # no previous file to put back, so restoring such a record deletes the file
    # at `backup_path` instead of copying anything over it.
    was_added: bool = False


class GameDLLBackup(msgspec.Struct):
    """
    Extended DLL backup model that includes game_id and dll_type for filtering.

    Used for per-game backup restore functionality where we need to filter
    and group backups by game and DLL type.
    """
    id: int
    game_dll_id: int
    game_id: int
    game_name: str
    dll_type: str
    dll_filename: str
    backup_path: str
    backup_size: int
    original_version: str | None = None
    backup_created_at: datetime = msgspec.field(default_factory=datetime.now)
    is_active: bool = True


class GameBackupSummary(msgspec.Struct):
    """
    Summary of backups for a specific game - for UI state checks.

    Provides aggregated backup information for a game including count,
    total size, and date range of backups.
    """
    game_id: int
    game_name: str
    backup_count: int
    total_backup_size: int
    dll_types: list[str]
    oldest_backup: datetime | None = None
    newest_backup: datetime | None = None


class GameWithBackupCount(msgspec.Struct):
    """
    Game info with backup count for filter dropdowns.

    Used in UI components to show games that have available backups.
    """
    game_id: int
    game_name: str
    launcher: str
    backup_count: int


class UpdateHistory(msgspec.Struct):
    """
    Update history database model.

    Tracks the history of DLL updates for analytics.
    """
    id: int
    game_dll_id: int
    success: bool
    from_version: str | None = None
    to_version: str | None = None
    updated_at: datetime = msgspec.field(default_factory=datetime.now)


class SteamImage(msgspec.Struct):
    """
    Steam image cache database model.

    Caches Steam CDN image URLs and local paths for game headers.
    """
    steam_app_id: int
    image_url: str
    local_path: str | None = None
    cached_at: datetime = msgspec.field(default_factory=datetime.now)
    fetch_failed: bool = False


# =============================================================================
# Configuration Structures (Phase 4)
# =============================================================================

class UpdatePreferencesConfig(msgspec.Struct):
    """
    Update preferences configuration.

    Controls which types of DLLs should be updated.
    """
    update_dlss: bool = True
    update_direct_storage: bool = True
    update_xess: bool = True
    update_fsr: bool = True
    update_streamline: bool = True
    create_backups: bool = True
    # Opt-in for PRE-RELEASE FidelityFX components. Deliberately default False and
    # deliberately NOT covered by `update_fsr`: AMD labels FSR Radiance Caching
    # "(Preview)" and ships it as 0.9.0, so updating it is not advisable and must
    # be an explicit, separately-acknowledged choice. See constants.PREVIEW_DLLS.
    update_fsr_radiance_cache: bool = False


class LauncherPathsConfig(msgspec.Struct):
    """
    Launcher paths configuration.

    Stores custom paths for each game launcher.
    """
    steam_path: str | None = None
    ea_path: str | None = None
    epic_path: str | None = None
    gog_path: str | None = None
    ubisoft_path: str | None = None
    battle_net_path: str | None = None
    xbox_path: str | None = None
    custom_path_1: str | None = None
    custom_path_2: str | None = None
    custom_path_3: str | None = None
    custom_path_4: str | None = None


class PerformanceConfig(msgspec.Struct):
    """
    Performance settings configuration.

    Controls thread pool sizes and other performance tuning.
    """
    max_worker_threads: int = 8

    def __post_init__(self):
        """Validate worker thread count"""
        if not 1 <= self.max_worker_threads <= 32:
            raise ValueError(f"max_worker_threads must be between 1 and 32, got {self.max_worker_threads}")


class UIPreferencesConfig(msgspec.Struct):
    """
    UI/UX preference configuration (persisted to config.toml [ui_preferences]).

    All fields use TOML-native scalar types so they survive a
    ``msgspec.toml`` round-trip without any None handling.
    """
    smooth_scrolling: bool = True
    grid_density: str = "comfortable"          # 'compact' | 'comfortable' | 'large'
    keep_games_in_memory: bool = True
    sort_preference: str = "name_asc"          # name_asc|name_desc|dll_count|outdated_first
    show_ignored_games: bool = True            # Games grid: list ignored games (dimmed)


class DiscordBannerConfig(msgspec.Struct):
    """Discord invite banner dismissal state ([discord_banner])."""
    dismissed: bool = False


class ImageCacheConfig(msgspec.Struct):
    """Image cache migration tracking ([image_cache])."""
    version: int = 0


class AppUpdatesConfig(msgspec.Struct):
    """
    Application self-update preferences ([app_updates]).

    ``dismissed_version`` records the release the user waved away from the
    version pill, so the badge stays hidden for that version but reappears for
    the NEXT one. Empty string means "nothing dismissed" - TOML has no null
    type, matching the convention in ``SteamAPIConfig``.
    """
    dismissed_version: str = ""
    check_on_launch: bool = True
    auto_download: bool = False


class SteamAPIConfig(msgspec.Struct):
    """
    Steam Web API credentials ([steam_api]).

    Empty strings represent "unset" - TOML has no null type, so we deliberately
    avoid ``None`` here to keep encoding trivial and lossless.
    """
    api_key: str = ""
    steam_id: str = ""
    auto_detected_steam_id: str = ""


class WindowStateConfig(msgspec.Struct):
    """
    Persisted window geometry ([window_state]).

    ``top``/``left`` are plain ints (window coordinates may legitimately be
    negative on multi-monitor setups), so a sentinel value can't distinguish
    "unset" from a real coordinate. ``has_position`` carries that presence bit
    instead, replacing the old empty-string encoding used by the INI backend.
    """
    width: int = 900
    height: int = 700
    top: int = 0
    left: int = 0
    has_position: bool = False
    maximized: bool = False


# =============================================================================
# Scanner/Updater Structures (Phase 5)
# =============================================================================

class ProcessedDLLResult(msgspec.Struct):
    """
    Result from DLL update operation.

    Returned by update_dll() function to indicate success/failure.

    ``skip_reason`` carries a human-readable explanation for the caller to
    surface when ``success`` is False for a benign reason (rather than the
    caller falling back to printing ``dll_type`` as the reason, which is all
    it had before). Left None when there is nothing more useful to say than
    "already up-to-date".
    """
    success: bool
    backup_path: str | None = None
    dll_type: str = "Unknown"
    skip_reason: str | None = None
    # The target was locked by another process (usually the running game).
    # Nothing was changed - no backup, no permission edits - so the caller
    # may simply try again later. The updater never sleeps on a lock itself:
    # a time.sleep() retry loop held an I/O worker thread for up to 6s per
    # locked file. process_dlls_parallel() retries locked targets in rounds
    # with a non-blocking anyio.sleep() instead.
    locked: bool = False


class DLLDiscoveryResult(msgspec.Struct):
    """
    Result from DLL discovery scan.

    Contains information about a discovered DLL and update availability.
    """
    dll_path: str
    launcher: str
    dll_type: str
    current_version: str | None = None
    latest_version: str | None = None
    update_available: bool = False


# =============================================================================
# UI Data Structures (Phase 6)
# =============================================================================

class DLLInfo(msgspec.Struct):
    """
    DLL information for UI display.

    Displayed in game cards showing DLL version info.
    """
    dll_type: str
    current_version: str
    latest_version: str
    update_available: bool


class GameCardData(msgspec.Struct):
    """
    Game card data for launcher cards.

    Contains game information and associated DLLs for UI display.
    """
    name: str
    path: str
    dlls: list[DLLInfo]


# =============================================================================
# High Performance Update Structures
# =============================================================================

class MemoryStatus(msgspec.Struct):
    """System memory status for high-performance mode decisions."""
    total_bytes: int
    available_bytes: int
    percent_used: float
    can_use_aggressive_mode: bool
    recommended_cache_mb: int


class CacheStats(msgspec.Struct):
    """Source DLL cache statistics."""
    dlls_cached: int
    total_size_bytes: int
    cache_hits: int
    cache_misses: int


class BackupEntry(msgspec.Struct):
    """Single backup entry in the manifest."""
    original_path: str
    backup_path: str
    original_size: int
    verified: bool = False


class BatchUpdateResult(msgspec.Struct):
    """Result from high-performance batch update."""
    mode_used: str  # "high_performance" | "standard" | "fallback"
    backups_created: int
    updates_succeeded: int
    updates_failed: int
    updates_skipped: int
    memory_peak_mb: float
    duration_seconds: float
    errors: list[dict[str, str]] = msgspec.field(default_factory=list)
    # Detailed tracking: list of dicts with game_name, dll_name, old_version, new_version
    detailed_updates: list[dict[str, str]] = msgspec.field(default_factory=list)
    detailed_skipped: list[dict[str, str]] = msgspec.field(default_factory=list)
    # True when the run was cut short by a user cancel; remaining DLLs are
    # recorded in detailed_skipped with reason "Cancelled by user".
    was_cancelled: bool = False


# =============================================================================
# GPU Detection Structures
# =============================================================================

class GPUArchitecture(StrEnum):
    """
    NVIDIA GPU architecture generations based on SM (Streaming Multiprocessor) version.

    Used for feature detection (e.g., DLSS overlay availability).
    """
    UNKNOWN = "Unknown"
    TURING = "Turing"           # SM 7.5 - RTX 20xx series
    AMPERE = "Ampere"           # SM 8.0/8.6/8.7 - RTX 30xx series
    ADA_LOVELACE = "Ada"        # SM 8.9 - RTX 40xx series
    BLACKWELL = "Blackwell"     # SM 10.0+ - RTX 50xx series


class GPUInfo(msgspec.Struct):
    """
    Detected NVIDIA GPU information.

    Contains architecture details used for feature detection.
    """
    name: str
    architecture: str  # GPUArchitecture value
    sm_version_major: int
    sm_version_minor: int
    vram_mb: int
    driver_version: str
    detection_method: str  # "nvml" | "fallback" | "manual"


# =============================================================================
# Linux DLSS SR Presets (DXVK-NVAPI)
# =============================================================================

class DLSSPreset(StrEnum):
    """
    DLSS render presets for Linux/DXVK-NVAPI (SR and RR).

    These presets control the internal rendering quality/performance balance
    when using DLSS through Proton/Wine with DXVK-NVAPI. The same value space
    is used for Super Resolution and Ray Reconstruction preset overrides.
    """
    DEFAULT = "default"
    LATEST = "latest"      # Always use the newest available preset
    PRESET_J = "preset_j"  # Transformer model (slightly less ghosting than K)
    PRESET_K = "preset_k"  # Lighter preset (RTX 20/30 recommended)
    PRESET_L = "preset_l"  # Balanced preset
    PRESET_M = "preset_m"  # Heavier preset (RTX 40/50 recommended)
    # Ray Reconstruction models - only D and F are offered for RR (see
    # _RR_PRESETS in linux_dlss_utils), mirroring the NVIDIA App's RR dropdown.
    PRESET_D = "preset_d"  # DLSS 4 Ray Reconstruction (first generation)
    PRESET_F = "preset_f"  # DLSS 4.5 Ray Reconstruction Gen 2

    @property
    def env_value(self) -> str:
        """Get DXVK-NVAPI environment variable value."""
        mapping = {
            "default": "",
            "latest": "render_preset_latest",
            "preset_j": "render_preset_j",
            "preset_k": "render_preset_k",
            "preset_l": "render_preset_l",
            "preset_m": "render_preset_m",
            "preset_d": "render_preset_d",
            "preset_f": "render_preset_f",
        }
        return mapping.get(self.value, "")

    @property
    def display_name(self) -> str:
        """Get human-readable display name."""
        names = {
            "default": "Default (No Override)",
            "latest": "Latest (Always Newest)",
            "preset_j": "Preset J (Transformer)",
            "preset_k": "Preset K (Lighter)",
            "preset_l": "Preset L (Balanced)",
            "preset_m": "Preset M (Heavier)",
            "preset_d": "Preset D (DLSS 4)",
            "preset_f": "Preset F (DLSS 4.5 Ray Reconstruction Gen 2)",
        }
        return names.get(self.value, self.value)


class LinuxDLSSConfig(msgspec.Struct, frozen=True):
    """
    Configuration for Linux Proton upscaler launch options.

    Used to generate Steam launch options covering DXVK-NVAPI DLSS overrides
    (SR/RR presets, FG override, debug overlay) and the community Proton
    forks' upscaler DLL upgrade variables (PROTON_DLSS_UPGRADE etc.). The
    generated `ENV=value ... %command%` string also works as environment
    settings in Heroic/Lutris.

    All new fields default to "off" so configs saved by older versions keep
    producing byte-identical launch options.
    """
    selected_preset: str = "default"      # DLSS SR render preset (DXVK-NVAPI)
    overlay_enabled: bool = False          # DXVK-NVAPI debug overlay (DLSSIndicator)
    wayland_enabled: bool = False
    hdr_enabled: bool = False
    # DLSS (NVIDIA) — DXVK-NVAPI DRS overrides + fork upgrade vars
    rr_preset: str = "default"             # Ray Reconstruction render preset
    fg_override: bool = False              # NGX_DLSS_FG_OVERRIDE=on
    dlss_upgrade: bool = False             # PROTON_DLSS_UPGRADE=1 (GE/CachyOS)
    dlss_indicator: bool = False           # PROTON_DLSS_INDICATOR=1 (GE/CachyOS)
    # FSR 4 (AMD) — fork upgrade vars
    fsr4_upgrade: bool = False             # PROTON_FSR4_UPGRADE=1
    fsr4_rdna3_mode: bool = False          # use PROTON_FSR4_RDNA3_UPGRADE instead
    fsr4_indicator: bool = False           # PROTON_FSR4_INDICATOR=1
    # XeSS (Intel) — fork upgrade var
    xess_upgrade: bool = False             # PROTON_XESS_UPGRADE=1


# =============================================================================
# Windows DLSS Presets (NvAPI Driver Settings) - SR / RR / FG
# =============================================================================

class WindowsDLSSPreset(StrEnum):
    """
    DLSS Super Resolution render presets for Windows via NvAPI Driver Settings.

    These map to the global override the NVIDIA App writes to the driver base
    profile (NGX_DLSS_SR_OVERRIDE_RENDER_PRESET_SELECTION). Setting a preset
    forces every DLSS title to use it regardless of the game's own request.

    See dlss_updater.nvapi_drs for the driver enum values.
    """
    DEFAULT = "default"      # No override - game/driver default
    LATEST = "latest"        # Always use the newest available preset
    PRESET_J = "preset_j"    # Transformer model (slightly less ghosting than K)
    PRESET_K = "preset_k"    # Default for DLAA/Quality/Balanced
    PRESET_L = "preset_l"    # Default for UltraPerformance (RTX 40+)
    PRESET_M = "preset_m"    # Default for Performance (RTX 40+)

    @property
    def display_name(self) -> str:
        """Human-readable display name."""
        names = {
            "default": "Default (No Override)",
            "latest": "Latest (Always Newest)",
            "preset_j": "Preset J (Transformer)",
            "preset_k": "Preset K (Quality/Balanced)",
            "preset_l": "Preset L (Sharper, RTX 40+)",
            "preset_m": "Preset M (Performance, RTX 40+)",
        }
        return names.get(self.value, self.value)

    @property
    def description(self) -> str:
        """Description of the preset's characteristics."""
        descriptions = {
            "default": "Let each game and the driver choose the preset (no global override).",
            "latest": "Always use the newest preset shipped with the driver/DLL.",
            "preset_j": "Transformer model. Less ghosting than K but may flicker slightly more.",
            "preset_k": "Default for DLAA/Quality/Balanced. Lighter, great on RTX 20/30.",
            "preset_l": "Sharper, more stable image with less ghosting. Peaks on RTX 40+.",
            "preset_m": "Preset L-like quality at near-K speed. Peaks on RTX 40+.",
        }
        return descriptions.get(self.value, "")


class WindowsDLSSModelPreset(StrEnum):
    """
    Model override for DLSS Ray Reconstruction (RR) via NvAPI Driver Settings.

    The driver accepts presets A-O on "Override DLSS-RR preset" (0x10E41DF7),
    but only D and F are meaningful models, so those are the two the NVIDIA App
    offers in its RR dropdown and the two mirrored here:

        Preset D - DLSS 4 Ray Reconstruction (first generation)
        Preset F - DLSS 4.5 Ray Reconstruction Gen 2

    See dlss_updater.nvapi_drs for the driver enum values.
    """
    DEFAULT = "default"    # No override - game/driver default
    LATEST = "latest"      # Always use the newest model
    PRESET_D = "preset_d"  # DLSS 4 Ray Reconstruction (first generation)
    PRESET_F = "preset_f"  # DLSS 4.5 Ray Reconstruction Gen 2

    @property
    def display_name(self) -> str:
        names = {
            "default": "Default (No Override)",
            "latest": "Latest (Newest Model)",
            "preset_d": "Preset D (DLSS 4)",
            "preset_f": "Preset F (DLSS 4.5 Ray Reconstruction Gen 2)",
        }
        return names.get(self.value, self.value)


class WindowsDLSSFGPreset(StrEnum):
    """
    Frame Generation (FG) preset override via NvAPI Driver Settings.

    FG exposes a couple of named model presets (A, B) in addition to
    Default/Latest. Higher lettered presets exist in the driver enum but are
    undocumented internal variants and are intentionally not surfaced.
    """
    DEFAULT = "default"   # No override - game/driver default
    LATEST = "latest"     # Always use the newest model
    PRESET_A = "preset_a"
    PRESET_B = "preset_b"

    @property
    def display_name(self) -> str:
        names = {
            "default": "Default (No Override)",
            "latest": "Latest (Newest Model)",
            "preset_a": "Preset A",
            "preset_b": "Preset B",
        }
        return names.get(self.value, self.value)


class WindowsDLSSConfig(msgspec.Struct, frozen=True):
    """
    Configuration for the global Windows DLSS preset overrides (SR/RR/FG).

    Persisted to config.ini and applied to the NVIDIA driver base profile via
    NvAPI DRS (see dlss_updater.nvapi_drs).

    - selected_preset: SR (Super Resolution) preset key (WindowsDLSSPreset)
    - rr_preset:       RR (Ray Reconstruction) model key (WindowsDLSSModelPreset)
    - fg_preset:       FG (Frame Generation) model key (WindowsDLSSModelPreset)
    """
    selected_preset: str = "default"  # SR (name kept for back-compat)
    rr_preset: str = "default"
    fg_preset: str = "default"


# =============================================================================
# Per-Game DLSS Preset Overrides (NvAPI per-application profiles)
# =============================================================================

class GameDLSSPresets(msgspec.Struct):
    """
    Persisted per-game DLSS preset selections (SR/RR/FG) for a single game.

    Maps a game (by ``game_id``) to its resolved executable and the SR/RR/FG
    preset keys applied to the NVIDIA driver's per-application profile via
    ``dlss_updater.nvapi_drs.apply_presets_for_app``. The preset keys mirror the
    feature value maps in ``nvapi_drs`` ("default", "latest", "preset_k", ...).

    ``exe_path``/``exe_name`` are cached here so the resolver can short-circuit on
    subsequent loads (see ``exe_resolver.resolve_game_exe``). ``profile_name`` is
    the driver profile that governed the exe when the override was applied
    (NVIDIA's predefined profile name for known games, otherwise the friendly
    name we created the profile under).
    """
    game_id: int
    exe_name: str
    exe_path: str
    sr: str = "default"
    rr: str = "default"
    fg: str = "default"
    profile_name: str | None = None
    updated_at: datetime = msgspec.field(default_factory=datetime.now)


class ExeResolution(msgspec.Struct):
    """
    Result of resolving a game's primary executable for per-game DLSS overrides.

    ``exe_path is None`` is the SOLE signal to the UI that no executable could be
    determined automatically and a file picker should be offered - the resolver
    never raises for a not-found / I/O error, it downgrades to ``source="none"``.

    Fields:
        exe_path:    Fully-qualified path to the resolved exe (None when unresolved).
        exe_name:    Basename of the resolved exe (None when unresolved).
        source:      How the exe was resolved - one of
                     "cache" | "heuristic" | "driver" | "steam_manifest" | "user" | "none".
        confidence:  "high" | "medium" | "low".
        candidates:  Ranked list of candidate exe paths discovered by the
                     heuristic step (largest/most-likely first), useful for a UI
                     "pick the right exe" prompt when confidence is not high.
    """
    exe_path: str | None
    exe_name: str | None
    source: str       # "cache"|"heuristic"|"driver"|"steam_manifest"|"user"|"none"
    confidence: str   # "high"|"medium"|"low"
    candidates: list[str] = []
