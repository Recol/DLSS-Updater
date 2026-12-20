"""
Retired cache manager - no-op compatibility stub.

The former UnifiedCacheManager (policies, mmap handles, background cleanup
loop) was never started: ``initialize_cache_manager()`` had no caller, so the
only live use was ``await cache_manager.stop()`` at shutdown in
``ui_flet/views/main_view.py``, which stopped nothing. Importing the old module
still cost an ``asyncio``/``mmap``/dataclass setup at shutdown for no effect.

The names that code may import are kept as no-ops so nothing breaks; remove the
shutdown import in main_view and then delete this module.
"""


class UnifiedCacheManager:
    """No-op stand-in for the retired cache manager."""

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None


cache_manager = UnifiedCacheManager()


async def initialize_cache_manager() -> None:
    """No-op (the cache manager is retired)."""
    return None


async def shutdown_cache_manager() -> None:
    """No-op (the cache manager is retired)."""
    return None
