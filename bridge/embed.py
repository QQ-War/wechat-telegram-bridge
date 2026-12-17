"""Shared pieces for videos shown through a site's official embed player (Douyin, Bilibili).

The server never downloads the video page: it follows a share link's redirects (Location headers only) until
the URL names a video, and the Mini App then navigates in place to the official player.

The player is opened as the page itself rather than framed: iOS WebKit blocks third-party cookies in frames
(the players need theirs to fetch the video, so a framed player shows "加载失败") and does not reliably size
an iframe to the Mini App view.
"""
from __future__ import annotations

import html
import re
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

import httpx

from .article import (
    MAX_REDIRECTS,
    USER_AGENT,
    ArticleError,
    _safe_href,
    _safe_js_literal,
    normalize_url,
)
from .web import load_text

_PLAYER_TMPL_RE = re.compile(r"__(?:SRC_ATTR|SRC_JS|TITLE|NONCE)__")


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def on_host(host: str, *domains: str) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


async def resolve(url: str, session: Any, *, uses_curl: bool, net_errors: tuple[type[BaseException], ...],
                  hosts: tuple[str, ...], found: Callable[[str], bool], hop: Callable[[str], bool],
                  fallback: str, code: str) -> str:
    """Follow redirects from a share link until `found(url)`; anything else opens the original link instead."""
    try:
        current = normalize_url(url)
    except ValueError as e:
        raise ArticleError(fallback, code="invalid_url", fallback_original=True) from e
    if found(current):
        return current
    headers = ({"Accept-Language": "zh-CN,zh-Hans;q=0.9"} if uses_curl else {
        "User-Agent": USER_AGENT, "Accept-Language": "zh-CN,zh-Hans;q=0.9"})
    try:
        for _ in range(MAX_REDIRECTS + 1):
            async with session.stream("GET", current, headers=headers) as resp:
                if not resp.is_redirect:
                    # a dead short link, or a page we would have to run scripts to understand
                    raise ArticleError(fallback, code=f"{code}_http_{resp.status_code}", fallback_original=True)
                nxt = urljoin(current, resp.headers.get("location", ""))
            try:
                nxt_norm = normalize_url(nxt)
            except ValueError as e:
                raise ArticleError(fallback, code=f"{code}_off_host", fallback_original=True) from e
            if not on_host(host_of(nxt_norm), *hosts):
                raise ArticleError(fallback, code=f"{code}_off_host", fallback_original=True)
            if found(nxt_norm):
                return nxt_norm
            if not hop(nxt_norm):  # 图文 notes, profiles, live rooms, the home page for a deleted video, …
                raise ArticleError(fallback, code=f"{code}_not_video", fallback_original=True)
            current = nxt_norm
        raise ArticleError(fallback, code="too_many_redirects", fallback_original=True)
    except (httpx.HTTPError, *net_errors) as e:
        raise ArticleError(fallback, code="network", fallback_original=True) from e


def render_player(src: str, *, title: str, nonce: str = "") -> str:
    """Black handoff page: paints Telegram's header black, then replaces itself with the player."""
    safe_src = _safe_href(src)
    values = {
        "__SRC_ATTR__": html.escape(safe_src, quote=True),
        "__SRC_JS__": _safe_js_literal(safe_src),
        "__TITLE__": html.escape(title),
        "__NONCE__": html.escape(nonce, quote=True),
    }
    return _PLAYER_TMPL_RE.sub(lambda m: values[m.group(0)], PLAYER_HTML)


PLAYER_HTML = load_text("player.html")
