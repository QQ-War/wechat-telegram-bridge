"""Mini App link reader & in-place redirect routes (Xiaohongshu, Douyin, Bilibili, general links)."""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from collections.abc import Iterable
from urllib.parse import quote, urlsplit

from aiohttp import web

from .. import article as articles
from .. import bilibili, douyin, xhs
from .auth import READER_PREFIX, _ARTICLE_ID_RE, _MINIAPP_FRAME_ANCESTORS

log = logging.getLogger(__name__)

# Telegram's own links already open natively; sending them through the Mini App would only get in the way.
_NATIVE_HOSTS = ("t.me", "telegram.me", "telegram.dog", "telegram.org")
MAX_LINK_LEN = 4096
_ARTICLE_RETRY_COOLDOWN = 15.0
_ARTICLE_RETRY_TRACK_MAX = 512
_INLINE_URL_RE = re.compile(r"https?://[^\s<>\"'，。！？、；：（）【】《》“”‘’]+")
_MD_LINK_RE = re.compile(r"\[[^\]\n]+\]\((https?://[^)\s]+)\)")


def extract_inline_urls(text: str | None) -> list[str]:
    """Extract plain HTTP(S) URLs from message text using the same boundary rules as `history.html`."""
    if not text:
        return []
    urls: list[str] = []
    for m in _INLINE_URL_RE.finditer(text):
        u = m.group(0)
        while len(u) > 8 and u[-1] in ".,;!?)]}":
            u = u[:-1]
        if u:
            urls.append(u)
    return urls


def extract_markdown_urls(text: str | None) -> list[str]:
    """Extract HTTP(S) targets from Markdown `[label](url)` links (matching `favorites.html`)."""
    if not text:
        return []
    return [m.group(1) for m in _MD_LINK_RE.finditer(text) if m.group(1)]


def _is_plain_link(url: str | None) -> bool:
    url = (url or "").strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host or len(url) > MAX_LINK_LEN or any(c.isspace() for c in url):
        return False
    return not any(host == d or host.endswith("." + d) for d in _NATIVE_HOSTS)


class ReaderWebMixin:
    """Mini App article/video reader and redirector routes mixed into `WebApp`."""

    def reader_kind(self, url: str | None) -> str | None:
        """How the Mini App shows a link: "fetch" (note / embedded video, resolved ahead of time), "link" (any
        other web page, Official Account articles included, opened in place), or None (not through the Mini App)."""
        cfg = self.bridge.cfg.bridge
        if (cfg.xhs_reader and xhs.is_note_url(url) or cfg.douyin_reader and douyin.is_video_url(url)
                or cfg.bilibili_reader and bilibili.is_video_url(url)):
            return "fetch"
        if cfg.links_in_app and _is_plain_link(url):
            return "link"
        return None

    def article_link(self, url: str | None, *, prefetch: bool = True) -> str | None:
        """t.me Mini App link for a link card's button (None = keep the plain URL)."""
        kind = self.reader_kind(url) if self.app_name else None
        me = getattr(self.bridge, "bot_me", None)
        if kind is None or not (me and me.username):
            return None
        # other pages keep their exact URL; site readers use the canonical https form
        key = articles.normalize_url(url) if kind == "fetch" else url.strip()
        aid = self.bridge.store.article_id(key)
        if prefetch and kind == "fetch":  # share tokens expire; resolve while the card is fresh
            self._prefetch(key)
        return f"https://t.me/{me.username}/{quote(self.app_name)}?startapp={READER_PREFIX}{aid}"

    def supports_same_origin_reader(self, url: str | None) -> bool:
        """Whether `/read/{aid}` renders on our own origin (keeping Telegram's BackButton working).

        Xiaohongshu notes render inside same-origin `reader.html`; Official Account articles,
        plain web pages (`redirect.html`), and Douyin/Bilibili embed players (`player.html`) all
        replace the page with an external origin where our script and BackButton cannot survive.
        """
        cfg = self.bridge.cfg.bridge
        return bool(cfg.xhs_reader and xhs.is_note_url(url))

    def reader_page_url(self, url: str | None, *, back: bool = False) -> str:
        """Mini App reader URL for opening a link from an already-open Mini App (Moments, Favorites, History).

        When `back=True`:
        - Same-origin reader URLs (currently Xiaohongshu notes) return `/read/{aid}?back=1` so the page
          opens in place and Telegram's native BackButton returns cleanly to the caller.
        - Cross-origin redirecting targets (Official Account articles, ordinary web pages when
          `links_in_app=True`, Douyin/Bilibili embed players) return the `https://t.me/<bot>/<app>?startapp=r_<aid>`
          Mini App deep link (without eager prefetch) when `app_name` and `bot_me` are available. The caller
          opens it via `web_app_open_tg_link`, launching a separate Mini App sheet inside Telegram instead of
          jumping to an external browser (as `web_app_open_link` forces on iOS/Desktop) while keeping the
          caller Mini App and its scroll state intact.
        - Otherwise (disabled in config, Telegram-native link, or no `app_name`/`bot_me`), returns `""`.
        """
        if back:
            if self.supports_same_origin_reader(url):
                key = articles.normalize_url(url)
                aid = self.bridge.store.article_id(key)
                return f"{self.prefix}/read/{aid}?back=1"
            return self.article_link(url, prefetch=False) or ""
        kind = self.reader_kind(url)
        if kind is None:
            return ""
        key = articles.normalize_url(url) if kind == "fetch" else url.strip()
        aid = self.bridge.store.article_id(key)
        return f"{self.prefix}/read/{aid}"

    def reader_links_for_urls(self, urls: Iterable[str], *, back: bool = False) -> dict[str, str]:
        """Map each eligible raw URL to its Mini App reader path or `t.me` Mini App deep link."""
        out: dict[str, str] = {}
        for raw in urls:
            u = (raw or "").strip()
            if not u or u in out:
                continue
            if rurl := self.reader_page_url(u, back=back):
                out[u] = rurl
        return out

    def _prefetch(self, url: str) -> None:
        """Load a note while its share link's xsec_token is still fresh; the result lands in the cache."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if self.article_cache.get(url) is None and url not in self._article_fetches:
            self._spawn(self._load_article(url))

    async def _read(self, request: web.Request) -> web.Response:
        retry = request.query.get("retry", "") in ("1", "true", "yes")
        back = request.query.get("back", "") in ("1", "true", "yes")
        return await self._reader_response(request.match_info["aid"], force_refresh=retry, back=back)

    async def _reader_response(self, aid: str, *, force_refresh: bool = False, back: bool = False) -> web.Response:
        url = self.bridge.store.article_url(aid) if _ARTICLE_ID_RE.fullmatch(aid) else None
        nonce = secrets.token_urlsafe(12)
        status = 200
        if url is None:
            page = articles.render_page(None, error="文章链接已失效", nonce=nonce)
            status = 404
        elif self.reader_kind(url) in ("link", None):  # nothing to render: open the page itself, in place
            page = articles.render_redirect_page(url, reason="正在打开链接…", nonce=nonce, open_label="立即打开")
        else:
            retry_url = f"{self.prefix}/read/{aid}?retry=1" + ("&back=1" if back else "")
            effective_retry = force_refresh and self._allow_article_retry(aid, url)
            result = await self._load_article(url, force_refresh=effective_retry)
            if isinstance(result, articles.Article):
                # embedded videos hand over to the official player page; everything else is rendered here
                page = douyin.render_player(result, nonce=nonce) or bilibili.render_player(result, nonce=nonce)
                if page is None:
                    page = articles.render_page(result, nonce=nonce, retry_url=retry_url)
            elif result.fallback_original and not back:
                page = articles.render_redirect_page(url, reason=str(result), retry_url=retry_url, nonce=nonce)
                status = 200
            else:
                page = articles.render_page(None, error=str(result), source_url=url,
                                            nonce=nonce, retry_url=retry_url)
                status = 200 if result.fallback_original else 502
        return web.Response(
            text=page, status=status, content_type="text/html", charset="utf-8",
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
                     "Content-Security-Policy": (
                         "default-src 'none'; img-src https: data:; media-src https:; font-src https: data:; "
                         f"frame-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{nonce}'; "
                         f"base-uri 'none'; form-action 'none'; {_MINIAPP_FRAME_ANCESTORS}")},
        )

    def _allow_article_retry(self, aid: str, url: str) -> bool:
        """Per-article cooldown & inflight guard so unauthenticated `?retry=1` cannot spam upstream scrapes."""
        if url in self._article_fetches:
            return False
        retry_map = getattr(self, "_article_retry_at", None)
        if retry_map is None:
            return True
        now = time.monotonic()
        last = retry_map.get(aid, 0.0)
        if last and (now - last) < _ARTICLE_RETRY_COOLDOWN:
            return False
        retry_map[aid] = now
        retry_map.move_to_end(aid)
        while len(retry_map) > _ARTICLE_RETRY_TRACK_MAX:
            retry_map.popitem(last=False)
        return True

    async def _load_article(self, url: str, *, force_refresh: bool = False) -> articles.Article | articles.ArticleError:
        if force_refresh and url not in self._article_fetches:
            self.article_cache.delete(url)
            self.bridge.store.delete_cached_article(url)
        else:
            cached = self.article_cache.get(url)
            if cached is not None:
                return cached
            stored = self.bridge.store.get_cached_article(url)
            if stored is not None:
                art = articles.Article(
                    url=stored["url"], title=stored["title"], account=stored["account"],
                    author=stored["author"], published=stored["published"], cover=stored["cover"],
                    description=stored["description"], content=stored["content"],
                )
                self.article_cache.put(url, art)
                return art
        task = self._article_fetches.get(url)
        if task is None:  # one download per article even if the button is tapped repeatedly
            task = asyncio.create_task(self._fetch_article(url))
            self._article_fetches[url] = task
            task.add_done_callback(lambda _t: self._article_fetches.pop(url, None))
        return await asyncio.shield(task)  # a closed page must not cancel the shared download

    async def _fetch_article(self, url: str) -> articles.Article | articles.ArticleError:
        sem = getattr(self, "_article_fetch_sem", None)
        try:
            if sem is not None:
                async with sem:
                    with articles.use_fetcher(self.article_fetcher):
                        result: articles.Article | articles.ArticleError = await articles.fetch_article(url)
            else:
                with articles.use_fetcher(self.article_fetcher):
                    result = await articles.fetch_article(url)
        except articles.ArticleError as e:
            log.info("Reader could not load %s: [%s] %s", url, e.code, e)
            result = e
        except Exception as e:
            log.exception("Reader fetch of %s failed", url)
            result = articles.ArticleError(f"加载失败（{type(e).__name__}）")
        self.article_cache.put(url, result)
        if isinstance(result, articles.Article):
            self.bridge.store.save_cached_article(url, {
                "url": result.url, "title": result.title, "account": result.account,
                "author": result.author, "published": result.published, "cover": result.cover,
                "description": result.description, "content": result.content,
            })
        return result
