"""Shared reader plumbing for the Mini App: one fetch session, caches, and the reader / handoff pages.

Site modules (xhs, douyin, bilibili) produce an `Article`; this module fetches through a reusable session and
renders it. WeChat Official Account articles are not fetched: their cards open the original page in place.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import html
import json
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from .mem import schedule_trim_memory
from .web import load_bytes

_UNSET = object()
_CurlAsyncSession: Any = _UNSET
_CURL_ERRORS: tuple[type[BaseException], ...] = ()


def _load_curl_cffi() -> tuple[Any, tuple[type[BaseException], ...]]:
    """Lazily import curl_cffi (libcurl-impersonate + BoringSSL) on first reader fetch."""
    global _CurlAsyncSession, _CURL_ERRORS
    if _CurlAsyncSession is _UNSET:
        try:
            from curl_cffi.requests import AsyncSession as _Session
            from curl_cffi.requests.exceptions import CurlError as _CurlBaseError, RequestException as _CurlReqError
            _CurlAsyncSession = _Session
            _CURL_ERRORS = (_CurlBaseError, _CurlReqError)
        except ImportError:  # pragma: no cover
            _CurlAsyncSession = None
            _CURL_ERRORS = ()
    return _CurlAsyncSession, _CURL_ERRORS


MAX_PAGE_BYTES = 12 * 1024 * 1024  # note pages are mostly inline script; several MB is common
FETCH_TIMEOUT = 20.0
MAX_REDIRECTS = 5
MAX_FETCH_CONCURRENCY = 2
SESSION_IDLE_TIMEOUT = 120.0  # close idle curl_cffi worker / session after 2 min to free TLS/pool memory
_WORKER_STREAM_LIMIT = 4 * 1024 * 1024  # 4 MiB max JSON response line from isolated article worker
IMPERSONATE_BROWSER = "safari_ios"
USER_AGENT = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
              "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1")


class ArticleError(Exception):
    """A user-facing reason why the article could not be shown."""

    def __init__(self, message: str, *, code: str = "error", fallback_original: bool = False):
        super().__init__(message)
        self.code = code
        self.fallback_original = fallback_original


@dataclass
class Article:
    url: str
    title: str
    account: str = ""
    author: str = ""
    published: int = 0
    cover: str = ""
    description: str = ""
    content: str = ""  # sanitized HTML of the article body ("" = show the description + cover only)
    media_kind: str = ""  # "", "video", "images" (structured hint for native chat extraction)
    has_explicit_title: bool = False
    image_urls: tuple[str, ...] = ()
    video_urls: tuple[str, ...] = ()
    video_size: tuple[int, int] = (0, 0)


def article_to_dict(art: Article) -> dict[str, Any]:
    """Serialize an `Article` into a JSON-compatible dict for subprocess IPC."""
    return {
        "url": art.url,
        "title": art.title,
        "account": art.account,
        "author": art.author,
        "published": int(art.published or 0),
        "cover": art.cover,
        "description": art.description,
        "content": art.content,
        "media_kind": art.media_kind,
        "has_explicit_title": bool(art.has_explicit_title),
        "image_urls": list(art.image_urls),
        "video_urls": list(art.video_urls),
        "video_size": [int(art.video_size[0]), int(art.video_size[1])],
    }


def article_from_dict(data: dict[str, Any]) -> Article:
    """Reconstruct an `Article` from JSON-decoded subprocess IPC data."""
    raw_size = data.get("video_size")
    vsize = (int(raw_size[0]), int(raw_size[1])) if isinstance(raw_size, (list, tuple)) and len(raw_size) == 2 else (0, 0)
    return Article(
        url=str(data.get("url") or ""),
        title=str(data.get("title") or ""),
        account=str(data.get("account") or ""),
        author=str(data.get("author") or ""),
        published=int(data.get("published") or 0),
        cover=str(data.get("cover") or ""),
        description=str(data.get("description") or ""),
        content=str(data.get("content") or ""),
        media_kind=str(data.get("media_kind") or ""),
        has_explicit_title=bool(data.get("has_explicit_title")),
        image_urls=tuple(str(u) for u in (data.get("image_urls") or ())),
        video_urls=tuple(str(u) for u in (data.get("video_urls") or ())),
        video_size=vsize,
    )


def _clean_https_host(parts) -> str:
    """Return clean lowercase hostname if URL has no userinfo and only standard port (None/80/443), else ''."""
    if parts.username is not None or parts.password is not None:
        return ""
    try:
        port = parts.port
    except ValueError:
        return ""
    if port not in (None, 80, 443):
        return ""
    host = (parts.hostname or "").strip().lower()
    if not host or any(c.isspace() for c in host):
        return ""
    return f"[{host}]" if ":" in host else host


def normalize_url(url: str) -> str:
    """https, lowercase host (no userinfo or non-standard port), no fragment: cache / article-id key."""
    parts = urlsplit(html.unescape((url or "").strip()))
    if parts.scheme.lower() not in ("http", "https"):
        raise ValueError("invalid_url")
    host = _clean_https_host(parts)
    if not host:
        raise ValueError("invalid_url")
    return urlunsplit(("https", host, parts.path, parts.query, ""))


_CURRENT_FETCHER: contextvars.ContextVar[ArticleFetcher | None] = contextvars.ContextVar(
    "_CURRENT_FETCHER", default=None)


async def _fetch_with_session(url: str, session: Any, *, uses_curl: bool) -> Article:
    from . import bilibili, douyin, xhs  # they import this module; keep the dependency one-way at import time
    net_errors = _load_curl_cffi()[1] if uses_curl else _CURL_ERRORS
    if xhs.is_note_url(url):
        return await xhs.fetch_note(url, session, uses_curl=uses_curl, net_errors=net_errors)
    for site in (douyin, bilibili):
        if site.is_video_url(url):
            return await site.fetch_video(url, session, uses_curl=uses_curl, net_errors=net_errors)
    raise ArticleError("此链接不支持阅读模式", code="invalid_url")


_DEFAULT_FETCH_WITH_SESSION = _fetch_with_session


class ArticleFetcher:
    """Reusable session (isolated `curl_cffi` worker subprocess, or in-process session) with concurrency cap."""

    def __init__(self, *, proxy: str = "", max_concurrency: int = MAX_FETCH_CONCURRENCY,
                 impersonate: str = IMPERSONATE_BROWSER, idle_timeout: float = SESSION_IDLE_TIMEOUT,
                 use_worker: bool = True):
        self.proxy = (proxy or "").strip()
        self.impersonate = impersonate
        self._max_concurrency = max(1, int(max_concurrency))
        self._idle_timeout = max(0.0, float(idle_timeout))
        self._use_worker = bool(use_worker)
        self._sem: asyncio.Semaphore | None = None
        self._session: Any = None
        self._uses_curl = False
        self._worker_proc: asyncio.subprocess.Process | None = None
        self._worker_reader_task: asyncio.Task[None] | None = None
        self._worker_lock: asyncio.Lock | None = None
        self._worker_pending: dict[int, asyncio.Future[Article]] = {}
        self._worker_next_id = 0
        self._active_requests = 0
        self._last_used: float = 0.0
        self._idle_handle: asyncio.TimerHandle | None = None
        self._idle_close_task: asyncio.Task | None = None

    def _should_use_worker(self) -> bool:
        return bool(
            self._use_worker
            and _CurlAsyncSession is _UNSET
            and _fetch_with_session is _DEFAULT_FETCH_WITH_SESSION
        )

    def _has_active_backend(self) -> bool:
        return self._session is not None or self._worker_proc is not None

    def _cancel_idle_close(self) -> None:
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None

    def _schedule_idle_close(self) -> None:
        self._cancel_idle_close()
        if self._idle_timeout <= 0 or not self._has_active_backend() or self._active_requests > 0:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._idle_handle = loop.call_later(self._idle_timeout, self._on_idle_timeout)

    def _on_idle_timeout(self) -> None:
        self._idle_handle = None
        if self._active_requests > 0 or not self._has_active_backend():
            return
        self._idle_close_task = asyncio.create_task(self._close_on_idle())

    async def _close_on_idle(self) -> None:
        try:
            await self._close_session()
        finally:
            self._idle_close_task = None
            schedule_trim_memory(min_interval=0.0)

    def _ensure_session(self) -> tuple[Any, bool]:
        if self._session is None:
            curl_cls, _ = _load_curl_cffi()
            if curl_cls is not None:
                self._session = curl_cls(
                    impersonate=self.impersonate,
                    timeout=FETCH_TIMEOUT,
                    allow_redirects=False,
                    proxy=self.proxy or None,
                    default_headers=True,
                )
                self._uses_curl = True
            else:
                self._session = httpx.AsyncClient(
                    timeout=FETCH_TIMEOUT,
                    follow_redirects=False,
                    proxy=self.proxy or None,
                    trust_env=False,
                )
                self._uses_curl = False
        return self._session, self._uses_curl

    async def _ensure_worker(self) -> asyncio.subprocess.Process:
        if self._worker_lock is None:
            self._worker_lock = asyncio.Lock()
        async with self._worker_lock:
            proc = self._worker_proc
            if proc is not None and proc.returncode is None and proc.stdin is not None and not proc.stdin.is_closing():
                return proc
            await self._close_worker_unlocked()
            opt_flags = ["-OO"] if sys.flags.optimize >= 2 else (["-O"] if sys.flags.optimize == 1 else [])
            cmd = [sys.executable, *opt_flags, "-m", "bridge._article_worker"]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=_WORKER_STREAM_LIMIT,
            )
            init_line = (
                json.dumps(
                    {
                        "op": "init",
                        "proxy": self.proxy,
                        "impersonate": self.impersonate,
                        "max_concurrency": self._max_concurrency,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
            ).encode("utf-8")
            if proc.stdin is None or proc.stdout is None:
                await self._terminate_proc(proc)
                raise OSError("Article worker subprocess missing stdio pipes")
            proc.stdin.write(init_line)
            await proc.stdin.drain()
            self._worker_proc = proc
            self._worker_reader_task = asyncio.create_task(self._read_worker_stdout(proc))
            return proc

    async def _read_worker_stdout(self, proc: asyncio.subprocess.Process) -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        try:
            while True:
                line = await stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(msg, dict):
                    continue
                req_id = msg.get("id")
                fut = self._worker_pending.pop(req_id, None) if isinstance(req_id, int) else None
                if fut is None or fut.done():
                    continue
                if msg.get("ok") and isinstance(msg.get("article"), dict):
                    fut.set_result(article_from_dict(msg["article"]))
                elif isinstance(msg.get("error"), dict):
                    err = msg["error"]
                    fut.set_exception(
                        ArticleError(
                            str(err.get("message") or "无法抓取页面"),
                            code=str(err.get("code") or "error"),
                            fallback_original=bool(err.get("fallback_original")),
                        )
                    )
                else:
                    exc_info = msg.get("exception") if isinstance(msg.get("exception"), dict) else {}
                    fut.set_exception(
                        ArticleError(
                            str(exc_info.get("message") or "抓取页面失败"),
                            code="fetch_failed",
                            fallback_original=True,
                        )
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            if self._worker_proc is proc:
                self._worker_proc = None
            pending = list(self._worker_pending.values())
            self._worker_pending.clear()
            for fut in pending:
                if not fut.done():
                    fut.set_exception(ArticleError("抓取工作进程意外退出", code="fetch_failed", fallback_original=True))

    async def _fetch_via_worker(self, url: str) -> Article:
        proc = await self._ensure_worker()
        if self._worker_lock is None:
            self._worker_lock = asyncio.Lock()
        loop = asyncio.get_running_loop()
        req_id = self._worker_next_id + 1
        self._worker_next_id = req_id
        fut: asyncio.Future[Article] = loop.create_future()
        self._worker_pending[req_id] = fut
        payload = (
            json.dumps({"op": "fetch", "id": req_id, "url": url}, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        try:
            async with self._worker_lock:
                if proc.stdin is None or proc.stdin.is_closing() or proc.returncode is not None:
                    raise BrokenPipeError("Article worker pipe closed")
                proc.stdin.write(payload)
                await proc.stdin.drain()
            return await fut
        except BaseException:
            self._worker_pending.pop(req_id, None)
            raise

    @staticmethod
    async def _terminate_proc(proc: asyncio.subprocess.Process) -> None:
        if proc.stdin is not None and not proc.stdin.is_closing():
            try:
                proc.stdin.write(b'{"op":"shutdown"}\n')
                await proc.stdin.drain()
            except Exception:
                pass
            try:
                proc.stdin.close()
                await proc.stdin.wait_closed()
            except Exception:
                pass
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    await proc.wait()

    async def _close_worker_unlocked(self) -> None:
        proc, self._worker_proc = self._worker_proc, None
        reader, self._worker_reader_task = self._worker_reader_task, None
        if proc is not None:
            await self._terminate_proc(proc)
        if reader is not None and reader is not asyncio.current_task():
            if not reader.done():
                reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
        pending = list(self._worker_pending.values())
        self._worker_pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(ArticleError("抓取服务已关闭", code="fetch_failed", fallback_original=True))

    async def fetch(self, url: str) -> Article:
        self._cancel_idle_close()
        self._active_requests += 1
        self._last_used = time.monotonic()
        try:
            if self._idle_close_task is not None and not self._idle_close_task.done():
                await self._idle_close_task
            if self._sem is None:
                self._sem = asyncio.Semaphore(self._max_concurrency)
            async with self._sem:
                if self._should_use_worker():
                    try:
                        return await self._fetch_via_worker(url)
                    except OSError:
                        await self._close_session()
                session, uses_curl = self._ensure_session()
                return await _fetch_with_session(url, session, uses_curl=uses_curl)
        finally:
            self._active_requests -= 1
            self._last_used = time.monotonic()
            if self._active_requests == 0:
                self._schedule_idle_close()

    async def close_if_idle(self, max_idle: float = 300.0, *, now: float | None = None) -> bool:
        """Close the cached worker subprocess or in-process session if idle for at least `max_idle` seconds."""
        if not self._has_active_backend() or self._active_requests > 0:
            return False
        cur = time.monotonic() if now is None else now
        if self._last_used > 0.0 and (cur - self._last_used) < max_idle:
            return False
        self._cancel_idle_close()
        task = self._idle_close_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            await task
        if not self._has_active_backend():
            return True
        await self._close_session()
        return True

    async def _close_session(self) -> None:
        if self._worker_lock is not None:
            async with self._worker_lock:
                await self._close_worker_unlocked()
        elif self._worker_proc is not None or self._worker_reader_task is not None:
            await self._close_worker_unlocked()
        if self._session is None:
            return
        sess, self._session = self._session, None
        if hasattr(sess, "aclose"):
            await sess.aclose()
        elif hasattr(sess, "close"):
            res = sess.close()
            if asyncio.iscoroutine(res):
                await res

    async def close(self) -> None:
        self._cancel_idle_close()
        task = self._idle_close_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            await task
        await self._close_session()


@contextlib.contextmanager
def use_fetcher(fetcher: ArticleFetcher | None):
    """Bind a reusable ArticleFetcher for calls to fetch_article() inside this context."""
    tok = _CURRENT_FETCHER.set(fetcher)
    try:
        yield
    finally:
        _CURRENT_FETCHER.reset(tok)


async def fetch_article(url: str, client: Any = None, *, proxy: str = "") -> Article:
    """Fetch a note / video page through the site module that handles its URL."""
    if isinstance(client, ArticleFetcher):
        return await client.fetch(url)
    if client is not None:
        return await _fetch_with_session(url, client, uses_curl=False)
    if (ctx_fetcher := _CURRENT_FETCHER.get()) is not None:
        return await ctx_fetcher.fetch(url)
    fetcher = ArticleFetcher(proxy=proxy)
    try:
        return await fetcher.fetch(url)
    finally:
        await fetcher.close()


class ArticleCache:
    """Small in-memory cache of parsed articles (and recent failures, briefly)."""

    def __init__(self, size: int = 16, ttl: float = 1800.0, fail_ttl: float = 60.0):
        self.size, self.ttl, self.fail_ttl = size, ttl, fail_ttl
        self._items: dict[str, tuple[float, Article | ArticleError]] = {}

    def get(self, url: str) -> Article | ArticleError | None:
        hit = self._items.get(url)
        if hit is None:
            return None
        ts, value = hit
        if time.monotonic() - ts > (self.fail_ttl if isinstance(value, ArticleError) else self.ttl):
            self._items.pop(url, None)
            return None
        self._items[url] = self._items.pop(url)  # LRU bump
        return value

    def put(self, url: str, value: Article | ArticleError) -> None:
        self._items.pop(url, None)
        self._items[url] = (time.monotonic(), value)
        while len(self._items) > self.size:
            self._items.pop(next(iter(self._items)))

    def delete(self, url: str) -> None:
        self._items.pop(url, None)

    def clear(self) -> bool:
        if not self._items:
            return False
        self._items.clear()
        return True


# ---------------------------------------------------------------------- reader page
_CHINA_TZ = timezone(timedelta(hours=8))  # the supported sites show publish times in Beijing time


def _fmt_date(ts: int) -> str:
    return datetime.fromtimestamp(ts, _CHINA_TZ).strftime("%Y-%m-%d %H:%M") if ts > 0 else ""


def _safe_js_literal(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")


def _safe_href(url: str, *, allow_relative: bool = False) -> str:
    """Allow only http(s) URLs (and optionally safe root-relative paths) in href/src attributes."""
    u = (url or "").strip()
    if not u:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in u):
        return ""
    if allow_relative and u.startswith("/") and not u.startswith("//"):
        return u
    try:
        parts = urlsplit(u)
    except ValueError:
        return ""
    if parts.scheme.lower() in ("http", "https") and parts.hostname:
        return u
    return ""


def render_template(template: str, replacements: dict[str, str]) -> str:
    """Single-pass placeholder substitution so values containing other placeholders are never re-expanded."""
    if not replacements:
        return template
    pattern = re.compile("|".join(re.escape(k) for k in replacements))
    return pattern.sub(lambda m: replacements[m.group(0)], template)


_READER_TMPL_RE = re.compile(r"__(?:TITLE|HEAD|BAR|NONCE|BODY)__")
_REDIRECT_TMPL_RE = re.compile(r"__(?:REASON|URL_ATTR|URL_JS|RETRY|OPEN|NONCE)__")


def render_page(article: Article | None, *, error: str = "", source_url: str = "",
                nonce: str = "", retry_url: str = "") -> str:
    url = _safe_href(article.url if article else source_url)
    safe_retry = _safe_href(retry_url, allow_relative=True)
    if article is not None:
        meta = " · ".join(x for x in (article.account, article.author if article.author != article.account else "",
                                      _fmt_date(article.published)) if x)
        if article.content:
            body = article.content
        else:
            safe_cover = _safe_href(article.cover)
            body = (f'<p>{html.escape(article.description)}</p>' if article.description else "") + \
                   (f'<p><img src="{html.escape(safe_cover, quote=True)}" referrerpolicy="no-referrer"></p>'
                    if safe_cover else "") + \
                   '<p class="wx-media">［此类文章暂不支持阅读模式，请打开原文查看］</p>'
        head = (f'<h1 class="title">{html.escape(article.title)}</h1>'
                + (f'<div class="meta">{html.escape(meta)}</div>' if meta else ""))
        title = article.title
        retry_btn = ""
    else:
        title = "无法打开文章"
        head = '<h1 class="title">无法打开文章</h1>'
        body = f'<p class="err">{html.escape(error or "文章不存在或链接已失效")}</p>'
        retry_btn = (f'<a class="retry" data-inapp="1" href="{html.escape(safe_retry, quote=True)}">重试</a>'
                     if safe_retry else "")
    open_btn = (f'<a class="open" id="open" data-inapp="1" href="{html.escape(url, quote=True)}">打开原文</a>'
                if url else "")
    bar_inner = f'<div class="bar-inner">{retry_btn}{open_btn}</div>' if (retry_btn or open_btn) else ""
    values = {
        "__TITLE__": html.escape(title),
        "__HEAD__": head,
        "__BAR__": bar_inner,
        "__NONCE__": html.escape(nonce, quote=True),
        "__BODY__": body,
    }
    return _READER_TMPL_RE.sub(lambda m: values[m.group(0)], load_bytes("reader.html").decode("utf-8"))


def render_redirect_page(source_url: str, *, reason: str = "", retry_url: str = "", nonce: str = "",
                         open_label: str = "立即打开原文") -> str:
    """Mini App handoff page: expands the Mini App and navigates in place to the original URL."""
    valid_url = _safe_href(source_url)
    valid_retry = _safe_href(retry_url, allow_relative=True)
    safe_url = html.escape(valid_url, quote=True)
    safe_reason = html.escape(reason or "正在打开原文…")
    retry_btn = (f'<a class="retry" data-inapp="1" href="{html.escape(valid_retry, quote=True)}">重试阅读模式</a>'
                 if valid_retry else "")
    open_btn = (f'<a class="open" data-inapp="1" href="{safe_url}">{html.escape(open_label)}</a>'
                if valid_url else "")
    values = {
        "__REASON__": safe_reason,
        "__URL_ATTR__": safe_url,
        "__URL_JS__": _safe_js_literal(valid_url),
        "__RETRY__": retry_btn,
        "__OPEN__": open_btn,
        "__NONCE__": html.escape(nonce, quote=True),
    }
    return _REDIRECT_TMPL_RE.sub(lambda m: values[m.group(0)], load_bytes("redirect.html").decode("utf-8"))
