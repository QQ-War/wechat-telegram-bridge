"""WeChat Moments Mini App entry points and shared helpers (agent-wechat >= 4.1.0)."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import logging
import re
import time

import httpx
from telethon import Button, errors

from .formatting import MEDIA_REASONS, _esc, _fmt_wx_text, _link_url, _msg_link, _reply_target, _short
from .wechat import WeChatError, is_group_id

log = logging.getLogger("moments")

_SELF_TOKENS = frozenset({"me", "self", "我", "自己"})
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'\]\)]+")
_URL_TRIM_TAIL = ".,;:!?，。；：！？、》】）'\""


def _split_leading_url(raw: str) -> tuple[str, str]:
    s = (raw or "").strip()
    if not s.lower().startswith(("http://", "https://")):
        return "", ""
    parts = s.split(None, 1)
    url = parts[0].rstrip(_URL_TRIM_TAIL)
    if not url.lower().startswith(("http://", "https://")):
        return "", ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    return url, rest


def _extract_first_http_url(text: str) -> str:
    m = _URL_IN_TEXT_RE.search(text or "")
    if not m:
        return ""
    url = m.group(0).rstrip(_URL_TRIM_TAIL)
    return url if url.lower().startswith(("http://", "https://")) else ""
_MOMENTS_OPEN_PROMPT = "点击下方按钮在 Mini App 中打开"
_MOMENTS_NO_WEB_APP = (
    "没有配置 Mini App 服务地址（<code>WEB_APP_URL</code>），无法在 Telegram 浏览微信朋友圈。"
    "配置方法见 README「配置 Telegram Mini App 与网页服务」。"
)

MOMENT_ERRORS = {
    "forbidden": "daemon 令牌缺少朋友圈所需的 read / media / send / read-state 权限",
    "insufficient_scope": "daemon 令牌缺少朋友圈所需的 read / media / send / read-state 权限",
    "invalid_moments_request": "朋友圈查询参数无效",
    "moment_not_found": "找不到该条朋友圈动态",
    "moment_media_unavailable": "该朋友圈媒体不可用或尚未缓存",
    "moments_media_download_failed": "朋友圈媒体下载失败，请稍后重试",
    "moments_media_integrity_failed": "朋友圈媒体校验失败",
    "moments_media_key_missing": "缺少朋友圈媒体解密密钥",
    "moments_media_source_invalid": "朋友圈媒体地址无效",
    "moments_media_source_not_allowed": "朋友圈媒体地址不在允许的服务器上",
    "moments_media_too_large": "朋友圈媒体超出大小限制",
    "moments_rejected": "微信拒绝了此次朋友圈操作（对方可能设置了权限限制）",
    "moments_reply_invalid": "朋友圈响应解析失败",
    "moments_request_failed": "朋友圈请求失败，请稍后重试",
    # agent-wechat v4.2.0: Moments interaction codes
    "moment_comment_not_deletable": "该评论暂时无法删除（缺少服务端评论 ID 或已被移除）",
    "moment_comment_not_found": "找不到该条朋友圈评论",
    "moment_comment_not_own": "只能删除自己发表的评论",
    "moment_reply_not_allowed": "无法回复非好友发表的评论",
    "moments_profile_refused": "本地微信资料库拒绝写入该朋友圈状态，请稍后刷新查看",
    "needs_review": "操作已提交但结果未知，为避免重复发送不会自动重试，请稍后刷新确认",
    "auth_required": "微信尚未登录，请先完成登录再试",
    "not_found": "找不到该朋友圈记录（或当前 agent-wechat 版本不支持该朋友圈接口）",
    # agent-wechat v4.3.0: Moments posting, own-post deletion & HTTPS cert verification
    "invalid_moment_post": "朋友圈内容、媒体或可见范围参数无效",
    "moment_not_own": "只能删除自己发表的朋友圈动态",
    "moment_delete_uncertain": "删除请求已发送但未收到微信回执，请刷新朋友圈确认（可重新删除）",
    "moment_post_media_too_large": "上传的图片或视频超出微信朋友圈大小限制",
    "moment_post_media_unsupported": "不支持该媒体格式（图片支持 JPG/PNG/BMP，视频支持 MP4/MOV/3GP）",
    "moment_post_video_duration": "朋友圈视频时长需大于 1 秒且不超过 30 秒",
    "moment_upload_unsupported": "当前 agent-wechat 运行环境不支持朋友圈媒体上传（需要 TLS 与视频转码支持）",
    "moments_media_certificate_mismatch": "朋友圈媒体服务器 HTTPS 证书校验失败，已拒绝下载",
    "upload_in_use": "该上传文件正在被其他发布任务使用，请稍后再试",
    "idempotency_conflict": "相同的请求键已用于其他内容，请重试",
    "idempotency_key_conflict": "相同的请求键已用于其他内容，请重试",
    # agent-wechat v4.4.0: Moments share-card thumbnail-only media, rich post covers & profile busy
    "moment_media_full_not_offered": "该分享卡片仅提供缩略图，不提供原图",
    "moment_cover_unavailable": "无法下载该分享卡片封面图片，请更换封面后重试",
    "invalid_moment_cover_url": "分享卡片封面图片地址无效（仅支持公网 HTTPS 图片地址）",
    "profile_busy": "微信资料正在同步写入，请稍后重试",
    "profile_unavailable": "微信资料暂时不可读，请稍后再试",
    # agent-wechat v4.5.0: Moments Channels streaming & Range errors
    "channels_download_failed": "视频号视频下载失败，请稍后重试",
    "channels_media_too_large": "视频号媒体超出大小限制",
    "channels_post_unavailable": "该视频号动态暂时不可用",
    "channels_range_not_satisfiable": "视频分段范围无效",
    "channels_unsupported_media": "暂不支持播放该视频号媒体类型",
    # agent-wechat v4.6.0: expired CDN media error surfaced from /download*
    "media_expired": "该朋友圈媒体已过期，无法播放",
    # agent-wechat v4.10.0: personal profile & Moments cover
    "own_cover_not_set": "当前未设置朋友圈封面",
    "own_cover_upload_failed": "更换朋友圈封面失败，请稍后重试",
    "invalid_own_profile_image": "封面图片格式无效或已损坏（支持 JPG/PNG/WebP/GIF）",
    "image_size_limit": "封面图片超过 10 MiB 大小限制",
    "own_profile_unavailable": "暂时无法读取个人资料，请稍后再试",
}


def _moment_api_error(e: WeChatError) -> str:
    if e.status == 403 and e.code not in MOMENT_ERRORS:
        return MOMENT_ERRORS["forbidden"]
    if e.status == 404 and e.code not in MOMENT_ERRORS:
        return MOMENT_ERRORS["not_found"]
    return MOMENT_ERRORS.get(e.code) or MEDIA_REASONS.get(e.code) or e.code


_LOCATION_SEP_RE = re.compile(r"\s*[·・•]\s*")


def _format_location(loc: dict | None) -> str:
    if not isinstance(loc, dict):
        return ""
    parts: list[str] = []
    for key in ("city", "name", "address"):
        raw = str(loc.get(key) or "").strip()
        if not raw:
            continue
        for seg in _LOCATION_SEP_RE.split(raw):
            val = seg.strip()
            if val and all(val != p and val not in p for p in parts):
                parts.append(val)
    return " · ".join(parts)


def _share_meta(share: dict | None) -> tuple[str, str, str]:
    """Return `(icon, label, safe_http_url)` for a `MomentShare`."""
    if not isinstance(share, dict):
        return "🔗", "分享", ""
    kind = str(share.get("kind") or "")
    icon, label = {
        "article": ("📄", "公众号文章"),
        "channels": ("📺", "视频号"),
        "channels_live": ("📡", "视频号直播"),
        "music": ("🎵", "音乐"),
        "ting_listen": ("🎧", "听一听"),
        "ting_category": ("📻", "听一听歌单"),
        "mini_program": ("🧩", "小程序"),
        "lite_app": ("⚡", "小应用"),
        "note": ("📝", "收藏笔记"),
        "link": ("🔗", "分享链接"),
    }.get(kind, ("🔗", "分享"))
    raw_url = str(share.get("url") or "").strip()
    url = raw_url if raw_url.startswith(("http://", "https://")) else ""
    return icon, label, url


def _moment_post_snippet(post: dict | None) -> str:
    """Short HTML preview of the referenced Moments post for real-time interaction notifications."""
    if not isinstance(post, dict) or post.get("deleted"):
        return ""
    if raw_text := " ".join(str(post.get("text") or "").split()):
        return _fmt_wx_text(_short(raw_text, 60))
    if isinstance(post.get("share"), dict):
        sh = post["share"]
        icon, label, _ = _share_meta(sh)
        stitle = " ".join(str(sh.get("title") or sh.get("subtitle") or "").split())
        return f"{icon} {_fmt_wx_text(_short(stitle, 50))}" if stitle else f"{icon} {label}"
    media = [m for m in (post.get("media") or []) if isinstance(m, dict)]
    if media:
        if any(m.get("kind") == "video" for m in media):
            return "🎬 视频动态"
        return f"📷 {len(media)} 张图片" if len(media) > 1 else "📷 图片动态"
    return ""


def _format_moment_notice(
    kind: str,
    from_name: str,
    comment_text: str,
    reply_target: str,
    post_snippet: str,
    *,
    with_open_prompt: bool = False,
) -> str:
    """Render a `moment_notice.committed` payload into concise Telegram HTML."""
    who = f"<b>{_esc(from_name)}</b>"
    body_text = _fmt_wx_text(_short(comment_text, 400)) if comment_text else ""

    if kind == "like":
        lines = ["❤️ <b>朋友圈点赞</b>", f"{who} 赞了你的朋友圈"]
        if post_snippet:
            lines.append(f"<blockquote>{post_snippet}</blockquote>")
    elif kind == "reply":
        target = "你" if not reply_target or reply_target == "你" else f"<b>{_esc(reply_target)}</b>"
        lines = ["💬 <b>朋友圈回复</b>", f"{who} 回复了{target}" + ("：" if body_text else "")]
        if body_text:
            lines.append(f"<blockquote>{body_text}</blockquote>")
        if post_snippet:
            lines.append(f"<i>动态：{post_snippet}</i>")
    elif kind == "comment":
        lines = ["💬 <b>朋友圈评论</b>", f"{who} 评论了你的朋友圈" + ("：" if body_text else "")]
        if body_text:
            lines.append(f"<blockquote>{body_text}</blockquote>")
        if post_snippet:
            lines.append(f"<i>动态：{post_snippet}</i>")
    elif kind == "mention":
        lines = ["🔔 <b>朋友圈提醒</b>", f"{who} 在朋友圈提到了你" + ("：" if body_text else "")]
        if body_text:
            lines.append(f"<blockquote>{body_text}</blockquote>")
            if post_snippet:
                lines.append(f"<i>动态：{post_snippet}</i>")
        elif post_snippet:
            lines.append(f"<blockquote>{post_snippet}</blockquote>")
    else:
        lines = ["🔔 <b>朋友圈互动</b>", f"{who} 与你的朋友圈有新互动" + ("：" if body_text else "")]
        if body_text:
            lines.append(f"<blockquote>{body_text}</blockquote>")
            if post_snippet:
                lines.append(f"<i>动态：{post_snippet}</i>")
        elif post_snippet:
            lines.append(f"<blockquote>{post_snippet}</blockquote>")

    body = "\n".join(lines)
    if with_open_prompt:
        sep = "\n" if body.endswith("</blockquote>") else "\n\n"
        return f"{body}{sep}{_MOMENTS_OPEN_PROMPT}"
    return body


class MomentsMixin:
    """WeChat Moments Mini App entry commands and real-time notice pushes. Mixed into Bridge."""

    def _moments_web_url(self, *, author: str = "", moment_id: str = "") -> str | None:
        wa = getattr(self, "web_app", None)
        if wa is None:
            return None
        return wa.moments_link(author=author, moment_id=moment_id)

    async def _moment_person_name(self, uid: str | None, fallback: str | None = None) -> str:
        uid_s = str(uid or "").strip()
        fb = str(fallback or "").strip()
        if uid_s and uid_s == self._self_wxid:
            return "我"
        if uid_s and not is_group_id(uid_s):
            remark, nick = await self._contact_names(uid_s)
            if remark or nick:
                return remark or nick
        return fb or uid_s or "未知用户"

    def _schedule_delete_moment_notice(self, notice_id: str, chat_id: int, msg_id: int, delay: float) -> None:
        """Auto-delete a pushed Moments notification after `delay` seconds and record completion in SQLite."""
        wait = max(0.0, float(delay))

        async def _drop() -> None:
            try:
                if wait > 0:
                    await asyncio.sleep(wait)
                try:
                    await self.bot.delete_messages(chat_id, [msg_id])
                except Exception as e:
                    log.info(
                        "Could not auto-delete moment notice %s (%s) in chat %s: %s",
                        notice_id, msg_id, chat_id, e,
                    )
                if not getattr(self.store, "_closed", False):
                    self.store.mark_moment_notice_deleted(notice_id)
            except asyncio.CancelledError:
                raise

        task = asyncio.create_task(_drop())
        self._notice_tasks.add(task)
        task.add_done_callback(self._notice_tasks.discard)

    def _resume_moment_notice_cleanups(self) -> None:
        """Re-schedule auto-cleanup for recent uncleaned Moments notices after a bridge restart."""
        ttl = getattr(self, "_moment_notice_ttl", 3600.0)
        if ttl is None or ttl < 0:
            return
        now = time.time()
        for rec in self.store.pending_moment_notices():
            remaining = max(0.0, float(rec["created_at"]) + float(ttl) - now)
            self._schedule_delete_moment_notice(rec["notice_id"], rec["tg_chat"], rec["tg_msg"], remaining)

    # --- real-time interaction notifications (agent-wechat >= 4.4.0 #1156) --------
    async def on_moment_notice_committed(self, data: dict) -> None:
        """Push a real-time Moments like/comment/reply/mention notice to the owner's bot chat."""
        if not self.cfg.bridge.moment_notifications:
            return
        nid = str(data.get("id") or "").strip()
        mid = str(data.get("momentId") or "").strip()
        if not nid or not mid:
            return
        if self.store.get_moment_notice(nid) is not None:
            return
        # Muted posts arrive read (`unread: False`); skip muted or already-read notices.
        if data.get("unread") is False:
            return
        frm = str(data.get("from") or "").strip()
        if frm and self._self_wxid and frm == self._self_wxid:
            return
        try:
            at_ts = int(data["at"]) if data.get("at") is not None else 0
        except (TypeError, ValueError):
            at_ts = 0
        since = float(getattr(self, "since", 0) or 0)
        if at_ts > 0 and since > 0 and at_ts < since - 60:
            return
        read_up_to = int(getattr(self, "_moment_notices_read_up_to", 0) or 0)
        if at_ts > 0 and read_up_to > 0 and at_ts < read_up_to:
            return

        kind = str(data.get("kind") or "other").strip().lower()
        from_name = await self._moment_person_name(frm, data.get("fromName"))
        comment_text = str(data.get("text") or "").strip()
        reply_target = ""
        if kind == "reply" and isinstance(data.get("replyTo"), dict):
            rt_user = str(data["replyTo"].get("user") or "").strip()
            if rt_user:
                reply_target = (
                    "你" if (self._self_wxid and rt_user == self._self_wxid)
                    else await self._moment_person_name(rt_user)
                )

        post_snippet = ""
        try:
            post = await self.wx.moment(mid, refresh=False)
            post_snippet = _moment_post_snippet(post)
        except (WeChatError, httpx.HTTPError, OSError):
            post_snippet = ""

        buttons = None
        if url := self._moments_web_url(moment_id=mid):
            buttons = [[Button.url("📸 查看动态", url)]]
        msg_html = _format_moment_notice(
            kind, from_name, comment_text, reply_target, post_snippet, with_open_prompt=bool(buttons),
        )

        sent = await self.notify(
            msg_html, parse_mode="html", buttons=buttons, link_preview=False, raise_transient=True,
        )
        if sent is not None and getattr(sent, "id", None) is not None and self.owner_id:
            self.store.save_moment_notice(
                nid, mid, str(data.get("commentId") or "").strip(), self.owner_id, int(sent.id), msg_html,
            )
            ttl = getattr(self, "_moment_notice_ttl", 3600.0)
            if ttl is not None and ttl >= 0:
                self._schedule_delete_moment_notice(nid, self.owner_id, int(sent.id), float(ttl))

    async def on_moment_notice_removed(self, data: dict) -> None:
        """Mark a previously pushed Moments notification when its comment is deleted."""
        nid = str(data.get("id") or "").strip()
        mid = str(data.get("momentId") or "").strip()
        cid = str(data.get("commentId") or "").strip()
        rec = self.store.find_moment_notice(notice_id=nid, moment_id=mid, comment_id=cid)
        if rec is None or rec["removed"]:
            return
        if rec.get("deleted"):
            self.store.mark_moment_notice_removed(rec["notice_id"])
            return
        base_html = rec["tg_text"] or "💬 <b>朋友圈互动</b>"
        buttons = None
        if url := self._moments_web_url(moment_id=rec["moment_id"]):
            buttons = [[Button.url("📸 查看动态", url)]]
        marker = "<i>↩️ 该评论已被删除</i>"
        if marker in base_html:
            updated_html = base_html
        elif buttons and base_html.endswith(f"\n{_MOMENTS_OPEN_PROMPT}"):
            prefix = base_html[: -(len(_MOMENTS_OPEN_PROMPT) + 1)].rstrip("\n")
            updated_html = f"{prefix}\n\n{marker}\n\n{_MOMENTS_OPEN_PROMPT}"
        else:
            updated_html = f"{base_html}\n\n{marker}"
        try:
            await self.bot.edit_message(
                rec["tg_chat"], rec["tg_msg"], updated_html,
                parse_mode="html", buttons=buttons, link_preview=False,
            )
        except errors.MessageNotModifiedError:
            pass
        except Exception as e:
            from .outbox import is_transient_tg_error
            if is_transient_tg_error(e):
                raise
            log.info("Could not mark removed moment notice %s: %s", rec["notice_id"], e)
        self.store.mark_moment_notice_removed(rec["notice_id"], updated_html)

    async def on_moment_notice_read(self, data: dict) -> None:
        """Handle `moment_notice.read` cross-device/local read-state sync events (agent-wechat >= 4.5.0)."""
        origin = str(data.get("origin") or "").strip() or "unknown"
        raw_up_to = data.get("upTo")
        try:
            up_to = int(raw_up_to) if raw_up_to is not None else 0
        except (TypeError, ValueError):
            up_to = 0
        try:
            updated = int(data.get("updated") or 0)
        except (TypeError, ValueError):
            updated = 0
        if up_to > 0 and up_to > int(getattr(self, "_moment_notices_read_up_to", 0) or 0):
            self._moment_notices_read_up_to = up_to
        log.debug(
            "Moments notices marked read (origin=%s, upTo=%s, updated=%d)",
            origin, up_to or None, updated,
        )

    async def on_moment_feed_updated(self, data: dict) -> None:
        """Record live `moment_feed.updated` friend-post wakeup metadata for the Moments Mini App (v4.11.0+)."""
        latest_id = str(data.get("latestMomentId") or "").strip()
        if not latest_id:
            return
        author = str(data.get("author") or "").strip()
        if author and self._self_wxid and author == self._self_wxid:
            return
        try:
            created_at = int(data["createdAt"]) if data.get("createdAt") is not None else 0
        except (TypeError, ValueError):
            created_at = 0
        read_up_to = int(getattr(self, "_moment_feed_read_up_to", 0) or 0)
        if created_at > 0 and read_up_to > 0 and created_at <= read_up_to:
            return
        prev = getattr(self, "_moment_feed_wakeup", None)
        if isinstance(prev, dict):
            prev_ts = int(prev.get("createdAt") or 0)
            if created_at > 0 and prev_ts > created_at:
                return
        author_name = str(data.get("authorName") or "").strip()
        self._moment_feed_wakeup = {
            "latestMomentId": latest_id,
            "author": author,
            "authorName": author_name,
            "createdAt": created_at,
        }
        log.debug(
            "Moments feed wakeup observed (latestMomentId=%s, author=%s, createdAt=%s)",
            latest_id, author or None, created_at or None,
        )

    async def on_moment_feed_read(self, data: dict) -> None:
        """Handle `moment_feed.read` local/remote read-state sync events (agent-wechat >= 4.11.0)."""
        origin = str(data.get("origin") or "").strip() or "unknown"
        cleared = bool(data.get("cleared"))
        raw_up_to = data.get("upTo")
        try:
            up_to = int(raw_up_to) if raw_up_to is not None else 0
        except (TypeError, ValueError):
            up_to = 0
        if up_to > 0 and up_to > int(getattr(self, "_moment_feed_read_up_to", 0) or 0):
            self._moment_feed_read_up_to = up_to
        wakeup = getattr(self, "_moment_feed_wakeup", None)
        if isinstance(wakeup, dict):
            w_ts = int(wakeup.get("createdAt") or 0)
            if cleared or raw_up_to is None or (up_to > 0 and (w_ts <= 0 or up_to >= w_ts)):
                self._moment_feed_wakeup = None
        log.debug(
            "Moments feed marked read (origin=%s, upTo=%s, cleared=%s)",
            origin, up_to or None, cleared,
        )

    def _mark_self_moment_seen(self, *, moment_id: str = "", up_to: int = 0) -> None:
        """Record a self-authored Moment ID / timestamp as already reflected in the Moments Mini App."""
        mid = str(moment_id or "").strip()
        if mid:
            seen = getattr(self, "_moment_self_seen_ids", None)
            if not isinstance(seen, OrderedDict):
                seen = OrderedDict()
                self._moment_self_seen_ids = seen
            seen[mid] = None
            seen.move_to_end(mid)
            while len(seen) > 64:
                seen.popitem(last=False)
        if up_to > 0 and up_to > int(getattr(self, "_moment_self_seen_up_to", 0) or 0):
            self._moment_self_seen_up_to = up_to
        pub = getattr(self, "_moment_self_published", None)
        if isinstance(pub, dict):
            p_id = str(pub.get("momentId") or "")
            p_ts = int(pub.get("createdAt") or 0)
            if (mid and p_id == mid) or (up_to > 0 and (p_ts <= 0 or up_to >= p_ts)):
                self._moment_self_published = None

    async def on_moment_published(self, data: dict) -> None:
        """Record live `moment.published` self-authored post metadata without touching friend-only feed indicators (v4.14.0+)."""
        moment_id = str(data.get("momentId") or "").strip()
        if not moment_id:
            return
        seen = getattr(self, "_moment_self_seen_ids", None)
        if isinstance(seen, (dict, set)) and moment_id in seen:
            return
        try:
            created_at = int(data["createdAt"]) if data.get("createdAt") is not None else 0
        except (TypeError, ValueError):
            created_at = 0
        seen_up_to = int(getattr(self, "_moment_self_seen_up_to", 0) or 0)
        if created_at > 0 and seen_up_to > 0 and created_at <= seen_up_to:
            return
        prev = getattr(self, "_moment_self_published", None)
        if isinstance(prev, dict):
            prev_ts = int(prev.get("createdAt") or 0)
            if created_at > 0 and prev_ts > created_at:
                return
        author = str(data.get("author") or self._self_wxid or "").strip()
        author_name = str(data.get("authorName") or "").strip()
        origin = str(data.get("origin") or "").strip() or "unknown"
        op_id = str(data.get("operationId") or "").strip()
        entry: dict = {
            "momentId": moment_id,
            "author": author,
            "authorName": author_name,
            "createdAt": created_at,
            "origin": origin,
        }
        if op_id:
            entry["operationId"] = op_id
        self._moment_self_published = entry
        log.debug(
            "Self-published Moment observed (momentId=%s, origin=%s, createdAt=%s)",
            moment_id, origin, created_at or None,
        )

    # --- commands -----------------------------------------------------------------
    async def cmd_moments(self, event, arg: str = "") -> None:
        """Private `/moments [好友名 | wxid | me | 动态ID]` command (alias `/pyq`, Mini App only)."""
        wa = getattr(self, "web_app", None)
        if wa is None:
            await event.reply(_MOMENTS_NO_WEB_APP, parse_mode="html")
            return
        if not self.wx_ready:
            await event.reply(
                "🔐 微信尚未登录，请先在手机微信上确认登录或扫码登录，也可以点击下方按钮重新发起登录。",
                buttons=self._wx_login_buttons(),
            )
            return

        raw = (arg or "").strip()
        try:
            if not raw:
                await event.reply(
                    _MOMENTS_OPEN_PROMPT,
                    parse_mode="html",
                    buttons=[[Button.url("朋友圈", wa.moments_link())]],
                    link_preview=False,
                )
                return

            low = raw.lower()
            if low in ("help", "?", "帮助"):
                await event.reply(
                    "<b>微信朋友圈（Mini App）</b>\n\n"
                    "• <code>/moments</code> — 打开朋友圈（别名 <code>/pyq</code>）\n"
                    "• <code>/moments 好友名或微信号</code> — 打开指定好友的朋友圈\n"
                    "• <code>/moments me</code> — 打开我的朋友圈\n"
                    "• <code>/moments 动态ID</code> — 打开指定朋友圈动态\n"
                    "• <code>/pyq https://... [配文]</code> — 分享网页或公众号文章到朋友圈\n\n"
                    "在任意桥接聊天中回复链接/公众号文章消息发送 <code>/pyq</code> 可一键转发到朋友圈；"
                    "在好友单聊中直接发送 <code>/moments</code> 或点 <code>/contact</code> 卡片上的「📸 朋友圈」也能打开 TA 的朋友圈。",
                    parse_mode="html",
                )
                return

            share_url, share_caption = _split_leading_url(raw)
            if share_url:
                did = wa.create_moments_share_draft(
                    url=share_url,
                    text=share_caption,
                    auto_resolve=True,
                )
                await event.reply(
                    f"点击下方按钮在朋友圈发布页中预览并发表：\n<code>{_esc(_short(share_url, 80))}</code>",
                    parse_mode="html",
                    buttons=[[Button.url("📸 分享链接到朋友圈", wa.moments_share_link(did))]],
                    link_preview=False,
                )
                return

            if raw.isdigit() and len(raw) >= 10:
                await event.reply(
                    _MOMENTS_OPEN_PROMPT,
                    parse_mode="html",
                    buttons=[[Button.url("查看朋友圈动态", wa.moments_link(moment_id=raw))]],
                    link_preview=False,
                )
                return

            if low in _SELF_TOKENS:
                self_id = await self._resolve_self_wxid()
                if not self_id:
                    await event.reply(
                        "⚠️ 暂时无法获取你的微信账号 ID，请稍后重试。",
                        parse_mode="html",
                    )
                    return
                await event.reply(
                    _MOMENTS_OPEN_PROMPT,
                    parse_mode="html",
                    buttons=[[Button.url("我的朋友圈", wa.moments_link(author=self_id))]],
                    link_preview=False,
                )
                return

            if raw.startswith("wxid_"):
                name = await self._moment_person_name(raw)
                await event.reply(
                    _MOMENTS_OPEN_PROMPT,
                    parse_mode="html",
                    buttons=[[Button.url(f"{_short(name, 26)}的朋友圈", wa.moments_link(author=raw))]],
                    link_preview=False,
                )
                return

            cands = await self.wx.search_contacts(raw, limit=8, relation="friend")
            cands = [c for c in cands if isinstance(c, dict) and c.get("id") and not is_group_id(str(c["id"]))]
            cands.sort(key=lambda c: bool(c.get("blocked")))
            if not cands:
                await event.reply(
                    f"没有找到匹配「<b>{_esc(raw)}</b>」的微信好友。\n\n"
                    "发送 <code>/moments</code> 打开朋友圈，或换个好友备注/昵称重试。",
                    parse_mode="html",
                )
                return
            if len(cands) == 1:
                cid = str(cands[0]["id"])
                cname = cands[0].get("displayName") or cands[0].get("remark") or cands[0].get("nickname") or cid
                suffix = "（黑名单）" if cands[0].get("blocked") else ""
                await event.reply(
                    _MOMENTS_OPEN_PROMPT,
                    parse_mode="html",
                    buttons=[[Button.url(f"{_short(cname, 22)}{suffix}的朋友圈", wa.moments_link(author=cid))]],
                    link_preview=False,
                )
                return

            names = [
                str(c.get("displayName") or c.get("remark") or c.get("nickname") or c["id"])
                for c in cands
            ]
            dup_names = {n for n in names if names.count(n) > 1}
            buttons = []
            for c, cname in zip(cands, names, strict=True):
                cid = str(c["id"])
                blocked_tag = "🚫 " if c.get("blocked") else ""
                label = f"{_short(cname, 18)} ({_short(cid, 12)})" if cname in dup_names else _short(cname, 24)
                buttons.append([Button.url(f"{blocked_tag}{label}的朋友圈", wa.moments_link(author=cid))])
            await event.reply(
                f"找到 {len(cands)} 位匹配「<b>{_esc(raw)}</b>」的好友：",
                parse_mode="html",
                buttons=buttons,
                link_preview=False,
            )
        except WeChatError as e:
            await event.reply(f"⚠️ 读取朋友圈失败：{_esc(_moment_api_error(e))}", parse_mode="html")

    async def cmd_chat_moments(
        self,
        chat_id: int,
        reply_to: int | None,
        wx_id: str,
        msg=None,
        arg: str = "",
        *,
        tg_side: str = "user",
    ) -> None:
        """`/moments` (alias `/pyq`) inside a bridged chat: open friend's album or share a replied link/URL."""
        cmd_msg_id = getattr(msg, "id", None)

        async def say(text: str, buttons=None) -> None:
            await self.bot.send_message(
                chat_id, text, parse_mode="html", buttons=buttons, reply_to=reply_to, link_preview=False,
            )

        async def say_panel(text: str, buttons=None) -> None:
            await self._reply_and_cleanup_cmd(
                chat_id, wx_id, cmd_msg_id, text,
                parse_mode="html", buttons=buttons, link_preview=False,
                delay=self._panel_notice_ttl, label="/moments miniapp",
            )

        wa = getattr(self, "web_app", None)
        if wa is None:
            await say(_MOMENTS_NO_WEB_APP)
            return
        if not self.wx_ready:
            await say("🔐 微信尚未登录，登录后再查看或分享朋友圈。")
            return

        raw_arg = (arg or "").strip()
        direct_url, direct_caption = _split_leading_url(raw_arg)
        if direct_url:
            did = wa.create_moments_share_draft(url=direct_url, text=direct_caption, auto_resolve=True)
            await say_panel(
                f"点击下方按钮在朋友圈发布页中预览并发表：\n<code>{_esc(_short(direct_url, 80))}</code>",
                [[Button.url("📸 分享链接到朋友圈", wa.moments_share_link(did))]],
            )
            return

        reply_id = _reply_target(msg) if msg is not None else None
        if reply_id:
            wx_msg_id = await self._resolve_replied_wx_msg_id(chat_id, reply_id, wx_id, tg_side)
            if not wx_msg_id:
                await say("找不到这条消息对应的微信记录，无法转发到朋友圈。")
                return
            try:
                wx_msg = await self.wx.message(wx_msg_id)
            except WeChatError as e:
                await say(f"⚠️ 读取原消息失败：{_esc(_moment_api_error(e))}")
                return
            link, _, is_native_link = _msg_link(wx_msg)
            share_url = _link_url(link) if link else ""
            title = str(link.get("title") or "").strip() if isinstance(link, dict) else ""
            source_name = str(link.get("sourceName") or "").strip() if isinstance(link, dict) else ""
            if not share_url:
                share_url = _extract_first_http_url(str(wx_msg.get("body") or ""))
            if not share_url:
                await say("这条消息不包含可分享的网页或公众号文章链接（目前支持转发链接与公众号文章到朋友圈）。")
                return
            thumb_bytes: bytes | None = None
            if is_native_link:
                try:
                    thumb_bytes = await self.wx.download_link_thumbnail(wx_msg)
                except Exception:
                    thumb_bytes = None
            did = wa.create_moments_share_draft(
                url=share_url,
                title=title,
                account_name=source_name,
                cover_bytes=thumb_bytes,
                text=raw_arg,
                auto_resolve=not title or thumb_bytes is None,
            )
            preview = _fmt_wx_text(_short(title, 60)) if title else f"<code>{_esc(_short(share_url, 60))}</code>"
            await say_panel(
                f"已准备好分享卡片：{preview}\n点击下方按钮在朋友圈发布页中配文并发表：",
                [[Button.url("📸 转发到朋友圈", wa.moments_share_link(did))]],
            )
            return

        if is_group_id(wx_id):
            await say(
                "👥 这是微信群聊，没有群朋友圈。请私聊机器人发送 <code>/moments</code> 打开朋友圈，"
                "或在群里回复链接/公众号文章消息发送 <code>/pyq</code> 转发到朋友圈。"
            )
            return
        try:
            name = await self._moment_person_name(wx_id)
        except WeChatError as e:
            await say(f"⚠️ 读取朋友圈失败：{_esc(_moment_api_error(e))}")
            return
        await say_panel(
            _MOMENTS_OPEN_PROMPT,
            [[Button.url(f"{_short(name, 26)}的朋友圈", wa.moments_link(author=wx_id))]],
        )
