"""Unified aiohttp Telegram Mini App & Web Server.

Hosts all browser / Telegram Mini App features behind a single loopback HTTP listener (`web_app_listen`)
and public HTTPS reverse proxy (`web_app_url`):
  - Real-time WeChat voice/video calls (`calls.py`)
  - Combined chat-history viewer (`history.py`)
  - WeChat Moments viewer (`moments.py`)
  - WeChat Favorites browser & editor (`favorites.py`)
  - WeChat Contact profile & label editor (`contacts.py`)
  - WeChat Group info & management (`groups.py`)
  - WeChat Address Book / Contacts directory (`directory.py`)
  - Link / video reader & in-place redirects (`reader.py`)
"""
from __future__ import annotations

import asyncio
import gzip
import logging
import time
from collections import OrderedDict
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from aiohttp import web

from .. import article as articles
from ..mem import schedule_trim_memory
from ..regions import clear_region_cache, region_cache_loaded
from ..web import clear_web_cache, web_cache_bytes
from .auth import (
    CONTACT_PREFIX,
    DIRECTORY_PREFIX,
    FAVORITES_PREFIX,
    GROUP_PREFIX,
    HISTORY_PREFIX,
    ME_PREFIX,
    MOMENTS_PREFIX,
    READER_PREFIX,
    RED_PACKET_PREFIX,
)
from .calls import CallSession, CallsWebMixin
from .contacts import _CONTACT_CACHE_TTL, ContactsWebMixin
from .directory import (
    _DIRECTORY_CACHE_TTL,
    _GROUP_BG_ENRICH_CONCURRENCY,
    _GROUP_META_CACHE_TTL,
    DirectoryWebMixin,
)
from .favorites import _FAV_MEDIA_CACHE_TTL, FavoritesWebMixin
from .groups import _GROUP_CACHE_TTL, GroupsWebMixin
from .history import HistoryWebMixin
from .me import MeWebMixin
from .media import WebAvatarMixin
from .moments import _MOMENT_SHARE_DRAFT_IDLE_TTL, MomentsWebMixin
from .reader import ReaderWebMixin
from .red_packets import RedPacketsWebMixin

if TYPE_CHECKING:  # pragma: no cover
    from ..core import Bridge

log = logging.getLogger(__name__)

_GZIP_MIN_BYTES = 1024
_GZIP_OFFLOAD_BYTES = 64 * 1024
_GZIP_CONTENT_TYPES = frozenset({
    "text/html",
    "application/json",
    "application/javascript",
    "text/javascript",
    "text/css",
})


@web.middleware
async def _gzip_middleware(request: web.Request, handler):
    resp = await handler(request)
    if (
        not isinstance(resp, web.Response)
        or resp.prepared
        or resp.status != 200
        or request.method == "HEAD"
        or "Content-Encoding" in resp.headers
        or "gzip" not in (request.headers.get("Accept-Encoding") or "").lower()
    ):
        return resp
    ctype = (resp.content_type or "").split(";")[0].strip().lower()
    if ctype not in _GZIP_CONTENT_TYPES:
        return resp
    body = resp.body
    if not isinstance(body, (bytes, bytearray, memoryview)) or len(body) < _GZIP_MIN_BYTES:
        return resp
    raw = bytes(body)
    if len(raw) >= _GZIP_OFFLOAD_BYTES:
        compressed = await asyncio.to_thread(gzip.compress, raw, 5)
    else:
        compressed = gzip.compress(raw, compresslevel=5)
    if len(compressed) >= len(raw):
        return resp
    resp.headers.pop("Content-Length", None)
    resp.body = compressed
    resp.headers["Content-Encoding"] = "gzip"
    vary = resp.headers.get("Vary", "")
    if "accept-encoding" not in vary.lower():
        resp.headers["Vary"] = f"{vary}, Accept-Encoding" if vary else "Accept-Encoding"
    return resp


class WebApp(
    CallsWebMixin,
    HistoryWebMixin,
    MomentsWebMixin,
    FavoritesWebMixin,
    ContactsWebMixin,
    GroupsWebMixin,
    DirectoryWebMixin,
    MeWebMixin,
    ReaderWebMixin,
    RedPacketsWebMixin,
    WebAvatarMixin,
):
    """Unified aiohttp server backing Telegram Mini App & web endpoints."""

    def __init__(self, bridge: Bridge, base_url: str, listen: str, app_name: str = ""):
        self.bridge = bridge
        self.base_url = base_url.rstrip("/")
        self.prefix = urlsplit(self.base_url).path.rstrip("/")
        host, _, port = listen.rpartition(":")
        self.host = host.strip("[]")
        self.port = int(port)
        self.app_name = app_name
        # web token -> ("call", call_id) | ("invite", invitation_id) | ("dial", dial_id)
        self.tokens: dict[str, tuple[str, str]] = {}
        self.clients: dict[str, set[web.WebSocketResponse]] = {}  # web token -> open pages
        self._ws_visible: dict[web.WebSocketResponse, bool] = {}  # page ws -> !document.hidden
        self.sessions: dict[str, CallSession] = {}  # call_id -> session
        self.page_diags: dict[str, dict[str, object]] = {}  # web token -> latest client audio diag
        self._ready_holds: int = 0
        self._tasks: set[asyncio.Task] = set()
        self._runner: web.AppRunner | None = None
        self.bound_port = self.port
        self.article_cache = articles.ArticleCache()
        self.article_fetcher = articles.ArticleFetcher(proxy=bridge.cfg.bridge.article_proxy)
        self._article_fetches: dict[str, asyncio.Task] = {}
        self._article_retry_at: OrderedDict[str, float] = OrderedDict()
        self._article_fetch_sem = asyncio.Semaphore(4)
        self._upload_sem = asyncio.Semaphore(3)
        self._history_allowed: OrderedDict[
            str, tuple[set[str], dict[str, tuple[str, str, str]], dict[str, list[str]], dict[str, list[str]]]
        ] = OrderedDict()
        self._history_item_locks: dict[tuple[str, str, bool], asyncio.Lock] = {}
        self._history_sticker_cache: OrderedDict[str, tuple[bytes, str, float]] = OrderedDict()
        self._history_sticker_cache_bytes: int = 0
        self._avatar_owner: str = ""
        self._avatar_cache: OrderedDict[str, tuple[bytes, str, float]] = OrderedDict()
        self._avatar_cache_bytes: int = 0
        self._avatar_missing: OrderedDict[str, float] = OrderedDict()
        self._avatar_versions: dict[str, int] = {}
        self._avatar_global_version: int = 0
        self._avatar_fetches: dict[tuple[str, str, bool, bool], asyncio.Task] = {}
        self._avatar_slots = asyncio.Semaphore(8)
        self._avatar_refresh_slots = asyncio.Semaphore(2)
        self._dir_avatar_refresh_gen: int = 0
        self._dir_avatar_refresh_until: float = 0.0
        self._dir_avatar_refreshed: set[str] = set()
        self._openim_discover_sem = asyncio.Semaphore(2)
        self._openim_rooms: OrderedDict[str, list[str]] = OrderedDict()
        self._openim_rooms_missing: OrderedDict[str, float] = OrderedDict()
        self._member_rooms: OrderedDict[str, list[str]] = OrderedDict()
        self._moments_entries: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._moments_allowed_avatars: OrderedDict[str, set[str]] = OrderedDict()
        self._moments_allowed_posts: OrderedDict[str, set[str]] = OrderedDict()
        self._moments_allowed_uploads: OrderedDict[str, set[str]] = OrderedDict()
        self._moments_media_kinds: OrderedDict[tuple[str, int], str] = OrderedDict()
        self._moments_media_cache: OrderedDict[tuple[str, int, str], tuple[bytes, str, str, float]] = OrderedDict()
        self._moments_media_cache_bytes: int = 0
        self._moments_media_inflight: dict[tuple[str, int, str], asyncio.Task] = {}
        self._moments_prewarm_sem: asyncio.Semaphore = asyncio.Semaphore(4)
        self._moments_share_drafts: OrderedDict[str, dict] = OrderedDict()
        self._moments_share_draft_bytes: int = 0
        self._own_avatar_cache: tuple[str, str, bytes, str, float] | None = None
        self._own_avatar_inflight: dict[tuple[str, str], asyncio.Task] = {}
        self._own_cover_cache: tuple[str, str, bytes, str, float] | None = None
        self._own_cover_inflight: dict[tuple[str, str], asyncio.Task] = {}
        self._own_hero_prewarm_task: asyncio.Task | None = None
        self._fav_note_summary_cache: OrderedDict[tuple[int, int], str] = OrderedDict()
        self._fav_note_full_text: OrderedDict[int, tuple[int, str]] = OrderedDict()
        self._fav_allowed_items: OrderedDict[str, dict[tuple[int, str], dict]] = OrderedDict()
        self._fav_allowed_channels: OrderedDict[str, set[int]] = OrderedDict()
        self._fav_allowed_uploads: OrderedDict[str, dict[str, dict]] = OrderedDict()
        self._fav_preview_cache: OrderedDict[tuple[int, int], dict] = OrderedDict()
        self._fav_note_html_cache: OrderedDict[tuple[int, int], dict] = OrderedDict()
        self._fav_media_cache: OrderedDict[tuple[int, str, str], tuple[bytes, str, str, float]] = OrderedDict()
        self._fav_media_cache_bytes: int = 0
        self._fav_avail_types_cache: tuple[str, list[str], float] | None = None
        self._fav_item_locks: dict[tuple[int, str, str], asyncio.Lock] = {}
        self._contact_entries: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._group_entries: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._group_allowed_avatars: OrderedDict[str, set[str]] = OrderedDict()
        self._directory_allowed_avatars: OrderedDict[str, set[str]] = OrderedDict()
        self._directory_snapshot_allowed: frozenset[str] = frozenset()
        self._red_packet_allowed_avatars: OrderedDict[str, tuple[set[str], str]] = OrderedDict()
        # In-memory TTL caches & singleflight tasks for instant Mini App loading
        self._bg_prewarm_enabled: bool = False
        self._bg_cache_interval: float = 300.0
        self._bg_cache_task: asyncio.Task | None = None
        self._last_web_access_at: float = 0.0
        self._contact_cache: OrderedDict[str, tuple[dict, float]] = OrderedDict()
        self._contact_inflight: dict[str, asyncio.Task] = {}
        self._labels_cache: tuple[tuple[list[dict], bool, str], float] | None = None
        self._labels_inflight: asyncio.Task | None = None
        self._directory_cache: tuple[dict, float] | None = None
        self._directory_preview: dict | None = None
        self._directory_job: asyncio.Task | None = None
        self._directory_inflight: asyncio.Task | None = None
        self._directory_dirty: bool = False
        self._directory_last_used_at: float = 0.0
        self._directory_prewarm_backoff_until: float = 0.0
        self._directory_prewarm_failures: int = 0
        self._group_cache: OrderedDict[str, tuple[tuple[dict, list[dict], bool], float]] = OrderedDict()
        self._group_inflight: dict[str, asyncio.Task] = {}
        # Lightweight per-group directory metadata cache (gid -> (meta_or_None, catalog_version, ts))
        self._group_meta_cache: OrderedDict[str, tuple[dict | None, str, float]] = OrderedDict()
        self._group_meta_wall_ts: dict[str, float] = {}
        self._group_explicit_left: dict[str, float] = {}
        self._group_meta_disk_owner: str = ""
        self._group_meta_disk_dirty: bool = False
        self._group_meta_invalidated: set[str] = set()
        self._group_meta_clear_disk: bool = False
        self._group_meta_enrich_task: asyncio.Task | None = None
        self._directory_group_sem = asyncio.Semaphore(4)
        self._directory_group_bg_sem = asyncio.Semaphore(_GROUP_BG_ENRICH_CONCURRENCY)

    # ------------------------------------------------------------------ HTTP lifecycle & routing
    def make_app(self) -> web.Application:
        health_path = self.prefix + "/healthz"

        @web.middleware
        async def _access_middleware(request: web.Request, handler):
            if request.path != health_path:
                self._last_web_access_at = time.monotonic()
            return await handler(request)

        app = web.Application(client_max_size=64 * 1024, middlewares=[_access_middleware, _gzip_middleware])
        p = self.prefix
        app.router.add_get(p + "/", self._page)
        if p:
            app.router.add_get(p, self._page)
        app.router.add_get(p + "/call/{token}", self._page)
        app.router.add_get(p + "/worklet.js", self._worklet)
        app.router.add_get(p + "/read/{aid}", self._read)
        app.router.add_get(p + "/history/{hid}", self._history_page)
        app.router.add_post(p + "/history/{hid}/data", self._history_data)
        app.router.add_get(p + "/history/{hid}/avatar/{uid}", self._history_avatar)
        app.router.add_get(p + "/history/{hid}/item/{item_id}/media", self._history_item_media)
        app.router.add_get(p + "/moments/{eid}", self._moments_page)
        app.router.add_post(p + "/moments/{eid}/data", self._moments_data)
        app.router.add_post(p + "/moments/{eid}/upload", self._moments_upload)
        app.router.add_get(p + "/moments/{eid}/avatar/{uid}", self._moments_avatar)
        app.router.add_get(p + "/moments/{eid}/media/{pid}/{index}", self._moments_media)
        app.router.add_get(p + "/moments/{eid}/cover", self._moments_cover)
        app.router.add_post(p + "/moments/{eid}/cover", self._moments_set_cover)
        app.router.add_get(p + "/moments/{eid}/draft-cover/{did}", self._moments_draft_cover)
        app.router.add_get(p + "/favorites/{eid}", self._favorites_page)
        app.router.add_post(p + "/favorites/{eid}/data", self._favorites_data)
        app.router.add_post(p + "/favorites/{eid}/upload", self._favorites_upload)
        app.router.add_get(p + "/favorites/{eid}/item/{fid}/{data_id}/media", self._favorites_item_media)
        app.router.add_get(p + "/favorites/{eid}/channels/{fid}/content", self._favorites_channels_media)
        app.router.add_get(p + "/contact/{eid}", self._contact_page)
        app.router.add_post(p + "/contact/{eid}/data", self._contact_data)
        app.router.add_get(p + "/contact/{eid}/avatar/{uid}", self._contact_avatar)
        app.router.add_get(p + "/contact/{eid}/remark-image", self._contact_remark_image)
        app.router.add_post(p + "/contact/{eid}/remark-image", self._contact_set_remark_image)
        app.router.add_get(p + "/group/{eid}", self._group_page)
        app.router.add_post(p + "/group/{eid}/data", self._group_data)
        app.router.add_get(p + "/group/{eid}/avatar/{uid}", self._group_avatar)
        app.router.add_get(p + "/group/{eid}/qr", self._group_qr)
        app.router.add_get(p + "/directory/{eid}", self._directory_page)
        app.router.add_post(p + "/directory/{eid}/data", self._directory_data)
        app.router.add_get(p + "/directory/{eid}/avatar/{uid}", self._directory_avatar)
        app.router.add_get(p + "/red-packet/{eid}", self._red_packet_page)
        app.router.add_post(p + "/red-packet/{eid}/data", self._red_packet_data)
        app.router.add_get(p + "/red-packet/{eid}/avatar/{uid}", self._red_packet_avatar)
        app.router.add_get(p + "/me/regions.json", self._me_regions)
        app.router.add_get(p + "/me/{eid}", self._me_page)
        app.router.add_post(p + "/me/{eid}/data", self._me_data)
        app.router.add_get(p + "/me/{eid}/avatar", self._me_avatar)
        app.router.add_post(p + "/me/{eid}/avatar", self._me_set_avatar)
        app.router.add_get(p + "/me/{eid}/cover", self._me_cover)
        app.router.add_post(p + "/me/{eid}/cover", self._me_set_cover)
        app.router.add_get(p + "/me/{eid}/qr", self._me_qr)
        app.router.add_post(p + "/me/{eid}/qr/reset", self._me_qr_reset)
        app.router.add_get(p + "/ws", self._ws)
        app.router.add_get(p + "/healthz", self._health)
        return app

    async def start(self) -> None:
        if self._runner is not None:
            return
        runner = web.AppRunner(self.make_app(), access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.port)
        await site.start()
        self._runner = runner
        self.bound_port = next((addr[1] for addr in runner.addresses if isinstance(addr, tuple)), self.port)
        self._ensure_bg_cache_task()
        log.info("Web App server listening on %s:%s (public URL %s)", self.host, self.port, self.base_url)

    async def stop(self) -> None:
        self._bg_prewarm_enabled = False
        for sess in list(self.sessions.values()):
            await sess.close()
        pending: list[asyncio.Task] = [
            *self._tasks,
            *self._article_fetches.values(),
            *self._avatar_fetches.values(),
            *self._contact_inflight.values(),
            *self._group_inflight.values(),
            *self._moments_media_inflight.values(),
            *self._own_avatar_inflight.values(),
            *self._own_cover_inflight.values(),
        ]
        if self._own_hero_prewarm_task is not None:
            pending.append(self._own_hero_prewarm_task)
            self._own_hero_prewarm_task = None
        if self._bg_cache_task is not None:
            pending.append(self._bg_cache_task)
            self._bg_cache_task = None
        if self._labels_inflight is not None:
            pending.append(self._labels_inflight)
            self._labels_inflight = None
        if self._directory_job is not None:
            pending.append(self._directory_job)
            self._directory_job = None
        if self._directory_inflight is not None:
            pending.append(self._directory_inflight)
            self._directory_inflight = None
        if self._group_meta_enrich_task is not None:
            pending.append(self._group_meta_enrich_task)
            self._group_meta_enrich_task = None
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._contact_inflight.clear()
        self._group_inflight.clear()
        self._moments_media_inflight.clear()
        self._own_avatar_inflight.clear()
        self._own_cover_inflight.clear()
        await self.article_fetcher.close()
        for conns in list(self.clients.values()):
            for ws in list(conns):
                await ws.close()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    # ------------------------------------------------------------------ background cache & invalidation
    def _ensure_bg_cache_task(self, *, interval: float | None = None) -> None:
        if interval is not None:
            self._bg_cache_interval = max(30.0, float(interval))
        if self._bg_cache_task is not None and not self._bg_cache_task.done():
            return
        self._bg_cache_task = asyncio.create_task(self._background_cache_loop())

    def start_background_cache(self, *, interval: float = 300.0) -> None:
        """Enable command-triggered prewarming and periodic background directory caching."""
        self._bg_prewarm_enabled = True
        self._ensure_bg_cache_task(interval=interval)

    async def _background_cache_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._bg_cache_interval)
                try:
                    await self.prune_idle_caches()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.debug("Idle cache sweep failed", exc_info=True)
                if not self._bg_prewarm_enabled or not self._is_wx_online_for_bg():
                    continue
                if self._is_directory_recently_used():
                    try:
                        await self.prewarm_directory(force=False)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        log.debug("Background directory cache warm-up failed", exc_info=True)
                else:
                    self._prune_idle_directory_caches()
        except asyncio.CancelledError:
            return

    async def prune_idle_caches(self, *, idle_seconds: float = 600.0, now: float | None = None) -> bool:
        """Evict expired TTL cache entries, and drop heavy in-memory caches when WebApp is idle."""
        cur = time.monotonic() if now is None else now
        evicted = False

        for uid in [k for k, v in self._avatar_cache.items() if cur >= v[2]]:
            if self._pop_avatar_cache(uid):
                evicted = True
        for uid in [k for k, exp in self._avatar_missing.items() if cur >= exp]:
            self._avatar_missing.pop(uid, None)
            evicted = True
        for uid in [k for k, exp in self._openim_rooms_missing.items() if cur >= exp]:
            self._openim_rooms_missing.pop(uid, None)
            evicted = True
        for key in [k for k, v in self._history_sticker_cache.items() if cur >= v[2]]:
            old = self._history_sticker_cache.pop(key, None)
            if old is not None:
                self._history_sticker_cache_bytes = max(0, self._history_sticker_cache_bytes - len(old[0]))
                evicted = True
        for key in [k for k, v in self._moments_media_cache.items() if cur >= v[3]]:
            old = self._moments_media_cache.pop(key, None)
            if old is not None:
                self._moments_media_cache_bytes = max(0, self._moments_media_cache_bytes - len(old[0]))
                evicted = True
        for key in [k for k, v in self._fav_media_cache.items() if (cur - v[3]) >= _FAV_MEDIA_CACHE_TTL]:
            old = self._fav_media_cache.pop(key, None)
            if old is not None:
                self._fav_media_cache_bytes = max(0, self._fav_media_cache_bytes - len(old[0]))
                evicted = True
        for uid in [k for k, (_, ts) in self._contact_cache.items() if (cur - ts) >= _CONTACT_CACHE_TTL]:
            self._contact_cache.pop(uid, None)
            evicted = True
        for gid in [k for k, (_, ts) in self._group_cache.items() if (cur - ts) >= _GROUP_CACHE_TTL]:
            self._group_cache.pop(gid, None)
            evicted = True
        expired_gm = [k for k, (_, _, ts) in self._group_meta_cache.items() if (cur - ts) >= _GROUP_META_CACHE_TTL]
        for gid in expired_gm:
            self._group_meta_cache.pop(gid, None)
            self._group_meta_wall_ts.pop(gid, None)
            evicted = True
        if expired_gm:
            self._group_meta_disk_owner = ""
        if self._directory_cache is not None and (cur - self._directory_cache[1]) >= _DIRECTORY_CACHE_TTL:
            self._directory_cache = None
            evicted = True
        if self._prune_share_drafts(now=cur, max_age=_MOMENT_SHARE_DRAFT_IDLE_TTL):
            evicted = True

        active_calls = bool(self.sessions) or any(self.clients.values())
        is_idle = (not active_calls) and (
            self._last_web_access_at <= 0.0 or (cur - self._last_web_access_at) >= idle_seconds
        )
        if is_idle:
            if self._moments_media_cache or self._moments_media_cache_bytes:
                self._moments_media_cache.clear()
                self._moments_media_cache_bytes = 0
                evicted = True
            if self._fav_media_cache or self._fav_media_cache_bytes:
                self._fav_media_cache.clear()
                self._fav_media_cache_bytes = 0
                evicted = True
            if self._history_sticker_cache or self._history_sticker_cache_bytes:
                self._history_sticker_cache.clear()
                self._history_sticker_cache_bytes = 0
                evicted = True
            if self._clear_avatar_cache():
                evicted = True
            if self._group_meta_disk_dirty or self._group_meta_clear_disk or self._group_meta_invalidated:
                await self._save_group_meta_snapshot(self._directory_identity())
            for cache_obj in (
                self._fav_note_html_cache,
                self._fav_note_full_text,
                self._fav_preview_cache,
                self._contact_cache,
                self._group_cache,
                self._group_meta_cache,
            ):
                if cache_obj:
                    cache_obj.clear()
                    evicted = True
            self._group_meta_wall_ts.clear()
            self._group_meta_disk_owner = ""
            if self._own_avatar_cache is not None:
                self._own_avatar_cache = None
                evicted = True
            if self._own_cover_cache is not None:
                self._own_cover_cache = None
                evicted = True
            if self._directory_preview is not None:
                self._directory_preview = None
                evicted = True
            if self._directory_cache is not None:
                self._directory_cache = None
                evicted = True
            if self._labels_cache is not None:
                self._labels_cache = None
                evicted = True
            if self.article_cache.clear():
                evicted = True
            if web_cache_bytes() > 0:
                evicted = True
            clear_web_cache()
            if region_cache_loaded():
                evicted = True
            clear_region_cache()
            if await self.article_fetcher.close_if_idle(max_idle=min(120.0, idle_seconds), now=cur):
                evicted = True
            shrink = getattr(getattr(self.bridge, "store", None), "shrink_memory", None)
            if callable(shrink):
                shrink()
            for client in (getattr(self.bridge, "user", None), getattr(self.bridge, "bot", None)):
                conn = getattr(getattr(client, "session", None), "_conn", None)
                if conn is not None and not getattr(conn, "in_transaction", False):
                    try:
                        conn.execute("PRAGMA shrink_memory")
                    except Exception:
                        pass

        if evicted or is_idle:
            schedule_trim_memory()
        return evicted

    def _bump_avatar_version(self, wx_id: str | None) -> None:
        if wx_id:
            self._avatar_versions[wx_id] = self._avatar_versions.get(wx_id, 0) + 1
            if len(self._avatar_versions) > 2048:
                self._avatar_versions.pop(next(iter(self._avatar_versions)))
        else:
            self._avatar_global_version += 1
            self._avatar_versions.clear()

    def invalidate_contact(self, wx_id: str | None = None) -> None:
        self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
        if wx_id:
            self._contact_cache.pop(wx_id, None)
            self._pop_avatar_cache(wx_id)
            self._avatar_missing.pop(wx_id, None)
            if self_id and wx_id == self_id:
                self._own_avatar_cache = None
                self._own_cover_cache = None
        else:
            self._contact_cache.clear()
            self._clear_avatar_cache()
            self._avatar_missing.clear()
            self._own_avatar_cache = None
            self._own_cover_cache = None
        self._bump_avatar_version(wx_id)
        self._directory_cache = None
        self._directory_dirty = True

    def invalidate_labels(self) -> None:
        self._labels_cache = None
        self._directory_cache = None
        self._directory_dirty = True

    def invalidate_group(self, room: str | None = None, *, keep_meta: bool = False) -> None:
        if room:
            self._group_cache.pop(room, None)
            if not keep_meta:
                in_leave_grace = self._group_explicit_left.get(room, 0.0) > time.monotonic()
                if not in_leave_grace:
                    self._group_meta_cache.pop(room, None)
                    self._group_meta_wall_ts.pop(room, None)
                    self._group_meta_invalidated.add(room)
                    self._group_meta_disk_dirty = True
                self._pop_avatar_cache(room)
                self._avatar_missing.pop(room, None)
                self._bump_avatar_version(room)
        else:
            self._group_cache.clear()
            if not keep_meta:
                if self._group_meta_enrich_task is not None:
                    self._group_meta_enrich_task.cancel()
                    self._group_meta_enrich_task = None
                self._group_meta_cache.clear()
                self._group_meta_wall_ts.clear()
                self._group_explicit_left.clear()
                self._group_meta_invalidated.clear()
                self._group_meta_clear_disk = True
                self._group_meta_disk_owner = ""
                self._group_meta_disk_dirty = True
                self._clear_avatar_cache()
                self._avatar_missing.clear()
                self._bump_avatar_version(None)
        self._directory_cache = None
        self._directory_dirty = True

    def mark_group_left(self, room: str) -> None:
        """Immediately record a left-group tombstone so directory filtering reflects leave without lag."""
        if not room:
            return
        now_m = time.monotonic()
        existing = self._group_meta_cache.get(room)
        ver = existing[1] if existing is not None else ""
        self._group_cache.pop(room, None)
        self._group_explicit_left[room] = now_m + 60.0
        if len(self._group_explicit_left) > 200:
            self._group_explicit_left = {k: v for k, v in self._group_explicit_left.items() if v > now_m}
        self._put_group_meta_cache(room, None, ver, now_m)
        self._pop_avatar_cache(room)
        self._avatar_missing.pop(room, None)
        self._bump_avatar_version(room)
        self._directory_cache = None
        self._directory_dirty = True

    def invalidate_directory(self) -> None:
        self._directory_cache = None
        self._directory_dirty = True

    def invalidate_all_caches(self, *, keep_group_meta: bool = False) -> None:
        self._clear_avatar_cache()
        self._avatar_missing.clear()
        self._openim_rooms_missing.clear()
        self._dir_avatar_refresh_until = 0.0
        self._dir_avatar_refreshed.clear()
        self._bump_avatar_version(None)
        self._directory_preview = None
        if self._directory_job is not None:
            self._directory_job.cancel()
            self._directory_job = None
        if self._directory_inflight is not None:
            self._directory_inflight.cancel()
            self._directory_inflight = None
        self._contact_cache.clear()
        self._labels_cache = None
        self._directory_cache = None
        self._directory_dirty = True
        self._directory_snapshot_allowed = frozenset()
        self._group_cache.clear()
        if not keep_group_meta:
            if self._group_meta_enrich_task is not None:
                self._group_meta_enrich_task.cancel()
                self._group_meta_enrich_task = None
            self._group_meta_cache.clear()
            self._group_meta_wall_ts.clear()
            self._group_explicit_left.clear()
            self._group_meta_invalidated.clear()
            self._group_meta_clear_disk = True
            self._group_meta_disk_owner = ""
            self._group_meta_disk_dirty = True
        self._moments_media_cache.clear()
        self._moments_media_cache_bytes = 0
        self._moments_media_kinds.clear()
        self._own_avatar_cache = None
        self._own_cover_cache = None
        self._fav_note_summary_cache.clear()
        self._fav_note_full_text.clear()
        self._fav_preview_cache.clear()
        self._fav_note_html_cache.clear()
        self._fav_media_cache.clear()
        self._fav_media_cache_bytes = 0
        self._fav_avail_types_cache = None

    async def _health(self, request: web.Request) -> web.Response:
        return web.Response(text="ok")

    async def _page(self, request: web.Request) -> web.Response:
        start = request.query.get("tgWebAppStartParam", "")
        if start.startswith(READER_PREFIX):  # reader links share the Mini App's single URL
            return await self._reader_response(start[len(READER_PREFIX):])
        if start.startswith(HISTORY_PREFIX):  # chat-history viewer links share the Mini App's single URL
            return self._history_shell(start[len(HISTORY_PREFIX):])
        if start.startswith(MOMENTS_PREFIX):  # Moments viewer links share the Mini App's single URL
            return self._moments_shell(start[len(MOMENTS_PREFIX):])
        if start.startswith(FAVORITES_PREFIX):  # Favorites viewer links share the Mini App's single URL
            return self._favorites_shell(start[len(FAVORITES_PREFIX):])
        if start.startswith(CONTACT_PREFIX):  # Contact profile & label editor links share the Mini App's single URL
            return self._contact_shell(
                start[len(CONTACT_PREFIX):], embedded=request.query.get("embedded") == "1",
            )
        if start.startswith(GROUP_PREFIX):  # Group info & management links share the Mini App's single URL
            return self._group_shell(start[len(GROUP_PREFIX):])
        if start.startswith(DIRECTORY_PREFIX):  # Address book / directory links share the Mini App's single URL
            return self._directory_shell(start[len(DIRECTORY_PREFIX):])
        if start.startswith(RED_PACKET_PREFIX):  # Ordinary red packet viewer/opener shares the Mini App's single URL
            return self._red_packet_shell(start[len(RED_PACKET_PREFIX):])
        if start.startswith(ME_PREFIX):  # Personal profile (Me) hub shares the Mini App's single URL
            return self._me_shell(start[len(ME_PREFIX):])
        return self._call_page_response()

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    log.debug("WebApp background task failed: %s", exc)

        task.add_done_callback(_done)
