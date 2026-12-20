"""
Image optimization utilities for thumbnail generation.

All operations are async/non-blocking using anyio.to_thread.run_sync() (bounded
by the shared thread_cpu CapacityLimiter) for the Pillow work and the file write.

This module is optimized for Python 3.14 free-threaded builds where the GIL
is disabled, allowing true parallel execution of thumbnail processing.
"""
import io
from pathlib import Path

import anyio
from PIL import Image

from .logger import setup_logger
from .concurrency_limiters import thread_cpu

logger = setup_logger()

# Configuration
# Thumbnails feed the full-bleed "hero card" in the game grid: the artwork fills
# the whole card edge-to-edge via BoxFit.COVER (see game_card.py, HERO_HEIGHT=204).
# A card renders up to ~320px CSS wide, i.e. ~640x408 physical px at 2x DPI. The
# primary asset (Steam library_hero.jpg, 3840x1240 / ~3.1:1) is wider than the
# card box, so COVER scales by HEIGHT and crops the sides — the shorter (vertical)
# dimension is what must stay sharp. MIN_DIMENSION=420 covers the 408px card height
# at 2x with a little headroom (for library_hero this yields ~1300x420). Never
# upscales, so smaller header.jpg fallbacks (460x215) keep their native size.
MIN_DIMENSION = 420  # Minimum size for the shorter dimension (height for landscape)
WEBP_QUALITY = 80  # Good balance of quality and compression


async def create_thumbnail(image_data: bytes) -> bytes:
    """
    Create optimized WebP thumbnail from raw image data.

    Non-blocking: CPU-intensive Pillow work runs in thread pool via to_thread().
    The GIL is released during image operations in Pillow 12.0+.

    Scales the source (Steam library_hero.jpg ~3840x1240, or header.jpg 460x215
    fallback) so the shorter dimension is MIN_DIMENSION, sharp enough for the
    full-bleed hero card's BoxFit.COVER crop. See MIN_DIMENSION for the rationale.

    Args:
        image_data: Raw image bytes (JPEG from Steam CDN)

    Returns:
        WebP thumbnail bytes (scaled so min dimension = MIN_DIMENSION, quality 80)
    """
    return await anyio.to_thread.run_sync(_process_thumbnail_sync, image_data, limiter=thread_cpu)


async def save_thumbnail(image_data: bytes, output_path: Path) -> None:
    """
    Create and save WebP thumbnail to disk.

    Non-blocking: decode, resize, encode AND the file write all happen in one
    bounded worker-thread hop (no separate async file I/O round trips).

    Args:
        image_data: Raw image bytes (JPEG from Steam CDN)
        output_path: Path to save the WebP thumbnail
    """
    size = await anyio.to_thread.run_sync(
        _save_thumbnail_sync, image_data, output_path, limiter=thread_cpu
    )
    logger.debug(f"Saved thumbnail: {output_path} ({size} bytes)")


def _save_thumbnail_sync(image_data: bytes, output_path: Path) -> int:
    """Process and write a thumbnail (worker thread). Returns bytes written."""
    thumb_data = _process_thumbnail_sync(image_data)
    with open(output_path, "wb") as f:
        f.write(thumb_data)
    return len(thumb_data)


def _target_size(width: int, height: int) -> tuple[int, int] | None:
    """Downscaled size (shorter side = MIN_DIMENSION), or None to keep as is."""
    if width > height:
        # Landscape image (Steam library_hero ~3840x1240 or header 460x215)
        # Scale by height to ensure cover works
        scale = MIN_DIMENSION / height
    else:
        # Portrait or square image - scale by width
        scale = MIN_DIMENSION / width
    # Only downscale, never upscale
    if scale >= 1.0:
        return None
    return int(width * scale), int(height * scale)


def _process_thumbnail_sync(image_data: bytes) -> bytes:
    """
    Synchronous thumbnail processing (runs in thread pool).

    This function is designed to be called via anyio.to_thread.run_sync() to
    avoid blocking the event loop. Pillow 12.0+ releases the GIL during image
    operations, enabling true parallelism on free-threaded Python.

    For landscape Steam art (library_hero ~3840x1240, or header.jpg 460x215),
    we resize so the shorter dimension (height) is at most MIN_DIMENSION pixels
    (downscale only). This keeps the full-bleed hero card sharp under BoxFit.COVER.

    JPEGs are decoded at reduced scale with ``draft()`` (libjpeg's DCT scaling,
    1/2, 1/4 or 1/8 - never below the target size), so a 3840x1240 hero is
    decoded at 1920x620 instead of full size: ~4x fewer pixels to decode,
    convert and filter. The final size is computed from the ORIGINAL dimensions,
    so the output is exactly the size it was before.

    Args:
        image_data: Raw image bytes

    Returns:
        WebP thumbnail bytes
    """
    with Image.open(io.BytesIO(image_data)) as img:
        target = _target_size(*img.size)

        # Must happen before anything loads pixel data (draft is a no-op after
        # load). JPEG/MPO only; draft keeps the decoded size >= the request.
        if target is not None and img.format in ("JPEG", "MPO"):
            img.draft("RGB", target)

        # Convert to RGB if necessary (WebP doesn't support all color modes)
        # Steam headers are typically RGB JPEG, but handle edge cases
        if img.mode in ('RGBA', 'P', 'LA', 'PA'):
            # For images with alpha, convert to RGB with white background
            if img.mode in ('RGBA', 'LA', 'PA'):
                background = Image.new('RGB', img.size, (255, 255, 255))
                if img.mode == 'PA':
                    img = img.convert('RGBA')
                elif img.mode == 'LA':
                    img = img.convert('RGBA')
                background.paste(img, mask=img.split()[-1])
                img = background
            else:
                img = img.convert('RGB')
        elif img.mode != 'RGB':
            img = img.convert('RGB')

        if target is not None and img.size != target:
            # reducing_gap=2.0 (thumbnail()'s default) pre-shrinks large
            # non-JPEG sources by an integer factor first; for drafted JPEGs
            # the remaining ratio is < 2, so it is a plain LANCZOS resize.
            img = img.resize(target, Image.Resampling.LANCZOS, reducing_gap=2.0)

        # Save as WebP with quality 80 and method 4 (balanced speed/compression)
        buffer = io.BytesIO()
        img.save(buffer, format='WEBP', quality=WEBP_QUALITY, method=4)
        return buffer.getvalue()
