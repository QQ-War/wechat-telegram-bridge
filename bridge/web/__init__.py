"""Static HTML/JS web assets for Mini App call and reader pages."""
from __future__ import annotations

import threading
from collections import OrderedDict
from pathlib import Path

_WEB_DIR = Path(__file__).resolve().parent
_WEB_BYTES_CACHE_MAX_ITEMS = 3
_WEB_BYTES_CACHE_MAX_BYTES = 512 * 1024
_WEB_BYTES_CACHE_LOCK = threading.Lock()
_WEB_BYTES_CACHE: OrderedDict[str, bytes] = OrderedDict()
_WEB_BYTES_CACHE_BYTES: int = 0


def load_text(name: str) -> str:
    """Read a UTF-8 static asset from bridge/web/ on demand without pinning wide strings in memory."""
    return (_WEB_DIR / name).read_text(encoding="utf-8")


def load_bytes(name: str) -> bytes:
    """Read a UTF-8 static asset as raw bytes backed by a small bounded LRU cache."""
    global _WEB_BYTES_CACHE_BYTES
    with _WEB_BYTES_CACHE_LOCK:
        cached = _WEB_BYTES_CACHE.get(name)
        if cached is not None:
            _WEB_BYTES_CACHE.move_to_end(name)
            return cached
    raw = (_WEB_DIR / name).read_bytes()
    if len(raw) > _WEB_BYTES_CACHE_MAX_BYTES:
        return raw
    with _WEB_BYTES_CACHE_LOCK:
        prev = _WEB_BYTES_CACHE.pop(name, None)
        if prev is not None:
            _WEB_BYTES_CACHE_BYTES = max(0, _WEB_BYTES_CACHE_BYTES - len(prev))
        _WEB_BYTES_CACHE[name] = raw
        _WEB_BYTES_CACHE_BYTES += len(raw)
        while (
            len(_WEB_BYTES_CACHE) > _WEB_BYTES_CACHE_MAX_ITEMS
            or _WEB_BYTES_CACHE_BYTES > _WEB_BYTES_CACHE_MAX_BYTES
        ):
            _, evicted = _WEB_BYTES_CACHE.popitem(last=False)
            _WEB_BYTES_CACHE_BYTES = max(0, _WEB_BYTES_CACHE_BYTES - len(evicted))
    return raw


def clear_web_cache() -> None:
    """Drop all cached static asset bytes."""
    global _WEB_BYTES_CACHE_BYTES
    with _WEB_BYTES_CACHE_LOCK:
        _WEB_BYTES_CACHE.clear()
        _WEB_BYTES_CACHE_BYTES = 0


def web_cache_bytes() -> int:
    """Return total bytes currently held in the bounded static asset byte cache."""
    with _WEB_BYTES_CACHE_LOCK:
        return _WEB_BYTES_CACHE_BYTES
