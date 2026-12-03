"""
Shared utilities for database operations.

Provides:
- CacheStats: Statistics dataclass for tracking cache performance
- Utility functions to eliminate code duplication
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass

from ..models import ImageInfo


# SQLite variable limit constant - used for batch operations
# SQLite has a limit of 999 variables, we use 500 for safety
CHUNK_SIZE = 500


@dataclass
class CacheStats:
    """Statistics about cache usage during a scan."""
    cache_hits: int = 0
    cache_misses: int = 0
    total_files: int = 0

    @property
    def hit_rate(self) -> float:
        """Return cache hit rate as percentage."""
        if self.total_files == 0:
            return 0.0
        return (self.cache_hits / self.total_files) * 100


def make_cache_key(filepath: str, mtime: float, size: int) -> str:
    """
    Create a cache key from file attributes.

    The key changes if the file is modified or its size changes.

    Args:
        filepath: Path to the file
        mtime: File modification time (from os.stat)
        size: File size in bytes

    Returns:
        Cache key string

    Known limitation:
        There is no content-hash fallback. If a file's bytes change while its
        mtime AND size both happen to stay identical (e.g. an in-place editor
        that preserves mtime, or two different same-length files swapped in
        with a faked timestamp), the cache will keep serving the old
        file_hash/perceptual_hash indefinitely - this key has no way to
        detect that case. Considered low-probability and not currently
        mitigated; a real fix would need a cheap content-sampling check added
        to the key, which is a larger change than fixing this docstring.
    """
    return f"{filepath}:{mtime}:{size}"


def get_file_stats(filepath: str) -> tuple[float, int]:
    """
    Get file mtime and size.

    Args:
        filepath: Path to the file

    Returns:
        Tuple of (mtime, size)
    """
    stat = os.stat(filepath)
    return stat.st_mtime, stat.st_size


def row_to_imageinfo(row: sqlite3.Row) -> ImageInfo:
    """
    Convert database row to ImageInfo object.

    Args:
        row: sqlite3.Row from database query

    Returns:
        ImageInfo object
    """
    # G1: dominant_color may not exist on older DB rows (before migration)
    try:
        dominant_color = row['dominant_color']
    except (IndexError, KeyError):
        dominant_color = None

    # media_type/duration may not exist on older DB rows (before video
    # support was added) - same non-destructive-migration fallback.
    try:
        media_type = row['media_type'] or 'image'
    except (IndexError, KeyError):
        media_type = 'image'
    try:
        duration = row['duration'] or 0.0
    except (IndexError, KeyError):
        duration = 0.0

    # sharpness_score/capture_date may not exist on older DB rows (before
    # this feature was added) - same non-destructive-migration fallback.
    try:
        sharpness_score = row['sharpness_score'] or 0.0
    except (IndexError, KeyError):
        sharpness_score = 0.0
    try:
        capture_date = row['capture_date']
    except (IndexError, KeyError):
        capture_date = None

    # phash_attempted may not exist on older DB rows - fall back to "attempted
    # iff there is a hash", which is exactly what the schema backfill does.
    perceptual_hash = row['perceptual_hash'] or ""
    try:
        phash_attempted = bool(row['phash_attempted']) or bool(perceptual_hash)
    except (IndexError, KeyError):
        phash_attempted = bool(perceptual_hash)

    return ImageInfo(
        path=row['path'],
        file_size=row['file_size'],
        width=row['width'] or 0,
        height=row['height'] or 0,
        pixel_count=row['pixel_count'] or 0,
        bit_depth=row['bit_depth'] or 0,
        format=row['format'] or "",
        file_hash=row['file_hash'] or "",
        perceptual_hash=perceptual_hash,
        quality_score=row['quality_score'] or 0.0,
        dominant_color=dominant_color,
        error=row['error'],
        media_type=media_type,
        duration=duration,
        sharpness_score=sharpness_score,
        capture_date=capture_date,
        phash_attempted=phash_attempted,
    )


__all__ = [
    'CHUNK_SIZE',
    'CacheStats',
    'make_cache_key',
    'get_file_stats',
    'row_to_imageinfo',
]
