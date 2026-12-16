"""Native Telegram Forward -> WeChat forwarding (`POST /v1/accounts/{a}/forwards` in agent-wechat >= 3.9.0).

Recognizes messages natively forwarded inside Telegram between bridged WeChat chats/topics:
- A single bridged message is forwarded natively via `POST /forwards` (`mode="separate"`), avoiding media re-upload
  and restoring the Mini App link when forwarding a `49/19` chat-history card.
- Multiple bridged messages selected and forwarded together are debounced into one batch and automatically
  combine-forwarded (`mode="combine"`, `49/19` chat-history card), replacing the scattered Telegram bubbles in the
  destination chat with the rendered WeChat-style summary card + clickable Mini App viewer link owned by the user
  (`self.user` in MTProto mode, falling back to `self.bot` only in bot-only modes).
- Unmatched (external Telegram) forwards and unforwardable WeChat types (e.g. voice notes)
  seamlessly fall back to regular Telegram -> WeChat sending.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime
import hashlib
import html
import logging
import re
import time

from telethon import errors, types, utils

from . import cards
from .botapi import BotApiFileTooBigError
from .contacts import CONTACT_ERRORS
from .emojis import replace_wx_emojis
from .formatting import (
    MEDIA_REASONS,
    TG_CAPTION_LIMIT,
    TG_TEXT_LIMIT,
    _chunks,
    _dead_chat,
    _esc,
    _fingerprint,
    _normalize_wx_text,
    _tg_msg_fingerprint,
    _topic_gone,
    enrich_history_items_from_sources,
    extract_channels_meta,
    format_chat_history_chunks,
    format_chat_history_compact,
    history_items_from_sources,
    quote_msg_summary,
)
from .groups import GROUP_ERRORS
from .store import Store
from .wechat import (
    APP,
    APP_BIG_XML,
    APP_CHANNELS,
    APP_FILE_TYPES,
    APP_FORWARDED,
    APP_QUOTE,
    IMAGE,
    LOCATION,
    OP_OK,
    TEXT,
    VIDEO,
    Media,
    WeChatError,
    _parse_msg_ts,
    can_combine_message,
    can_forward_message,
    is_group_id,
    is_sticker_message,
)

log = logging.getLogger("forwards")

FWD_MAX_ITEMS = 100
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_UNICODE_SPACE_RE = re.compile(r"[\u00a0\u2000-\u200a\u202f\u205f\u3000\t]+")
_INVISIBLE_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\ufe0f]")
_FALLBACK_FORWARD_CODES = frozenset({
    "message_not_found",
    "not_found",
    "unsupported_message_type",
    "unsupported_forward_message_type",
    "forward_unsupported_message_type",
    "unsupported_combine_message_type",
})


def _strip_html_plain(text: str | None) -> str:
    return html.unescape(_HTML_TAG_RE.sub("", text or "")).strip()


def _norm_match_text(text: str | None) -> str:
    """Normalize text for cross-platform Telegram <-> WeChat recovery matching (strips U+2005/invisible drift)."""
    s = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    s = _INVISIBLE_RE.sub("", s)
    s = _UNICODE_SPACE_RE.sub(" ", s)
    lines = [re.sub(r" +", " ", ln).strip() for ln in s.split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def _strip_bot_fwd_header(text: str | None) -> tuple[str, str, bool]:
    """Strip bridge bot's first-line sender header (`Sender [🔔@我]：` / `我（手机端）：`) from a forwarded message."""
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not raw.strip():
        return "", "", False
    first, sep, rest = raw.partition("\n")
    first_s = first.strip()
    if first_s == "我（手机端）：":
        return "我", rest if sep else "", True
    if first_s.endswith("：") and len(first_s) <= 96:
        head = first_s[:-1].strip()
        for tag in (" 🔔@我", " 📢@所有人", "🔔@我", "📢@所有人"):
            if head.endswith(tag):
                head = head[:-len(tag)].strip()
                break
        if head:
            return head, rest if sep else "", False
    return "", raw, False


def _classify_tg_fwd_media(msg: object) -> tuple[str, str]:
    """Return `(media_kind, filename)` for a Telegram message during fallback source recovery."""
    media_uid = _extract_tg_media_uid(msg)
    if not media_uid:
        return "", ""
    if media_uid.startswith("photo:") or getattr(msg, "photo", None):
        return "image", ""
    if media_uid.startswith("geo:"):
        return "location", ""
    fname = str(getattr(getattr(msg, "file", None), "name", None) or "").strip()
    is_sticker = bool(getattr(msg, "sticker", None))
    is_video = bool(getattr(msg, "video", None) or getattr(msg, "video_note", None))
    media = getattr(msg, "media", None)
    doc = getattr(media, "document", None) if isinstance(media, types.MessageMediaDocument) else None
    if doc is not None:
        for attr in getattr(doc, "attributes", None) or ():
            if isinstance(attr, types.DocumentAttributeSticker):
                is_sticker = True
            elif isinstance(attr, types.DocumentAttributeVideo):
                is_video = True
            elif isinstance(attr, types.DocumentAttributeFilename) and not fname:
                fname = str(getattr(attr, "file_name", None) or "").strip()
    if is_sticker:
        return "sticker", ""
    if is_video:
        return "video", fname
    return "file", fname


def _extract_entity_urls(msg: object) -> set[str]:
    urls: set[str] = set()
    for ent in getattr(msg, "entities", None) or ():
        u = getattr(ent, "url", None)
        if isinstance(u, str) and u:
            urls.add(u)
    return urls


def _digest(*parts: object) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:16]


def _normalize_fwd_text_hash(text: str | None) -> str:
    s = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not s:
        return ""
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:32]


def _extract_tg_msg_date(obj: object) -> int:
    d = getattr(obj, "date", None)
    if isinstance(d, datetime):
        return int(d.timestamp())
    if isinstance(d, (int, float)) and not isinstance(d, bool):
        return int(d)
    return 0


def _extract_tg_media_uid(msg: object) -> str:
    """Stable cross-forward Telegram media identifier (`file_unique_id` for Bot API, `photo/doc/geo` id for Telethon)."""
    if uid := getattr(msg, "_media_uid", ""):
        return str(uid)
    media = getattr(msg, "media", None)
    if media is None or isinstance(media, (types.MessageMediaEmpty, types.MessageMediaWebPage, types.MessageMediaDice)):
        return ""
    if isinstance(media, types.MessageMediaPhoto):
        photo = getattr(media, "photo", None)
        pid = getattr(photo, "id", None)
        return f"photo:{pid}" if pid is not None else "photo:unknown"
    if isinstance(media, types.MessageMediaDocument):
        doc = getattr(media, "document", None)
        did = getattr(doc, "id", None)
        return f"doc:{did}" if did is not None else "doc:unknown"
    if isinstance(media, (types.MessageMediaGeo, types.MessageMediaVenue)):
        geo = getattr(media, "geo", None)
        lat = getattr(geo, "lat", None)
        lng = getattr(geo, "long", None)
        if isinstance(lat, (int, float)) and isinstance(lng, (int, float)):
            return f"geo:{lat:.5f},{lng:.5f}"
    if uid := getattr(media, "unique_id", None):
        return f"uid:{uid}"
    return ""


def _extract_tg_fwd_info(msg: object) -> dict | None:
    """Extract normalized Telegram native-forward metadata from Telethon `MessageFwdHeader` or Bot API `fwd_from`."""
    fwd = getattr(msg, "fwd_from", None)
    if fwd is None:
        return None
    fwd_date = _extract_tg_msg_date(fwd)
    origin_type = str(getattr(fwd, "origin_type", "") or "")
    from_user_id = getattr(fwd, "from_user_id", None)
    from_chat_id = getattr(fwd, "from_chat_id", None)
    direct_msg_id = getattr(fwd, "saved_from_msg_id", None) or getattr(fwd, "channel_post", None)
    from_name = getattr(fwd, "from_name", None)

    if from_user_id is None and from_chat_id is None:
        from_id = getattr(fwd, "from_id", None)
        if isinstance(from_id, types.PeerUser):
            from_user_id = int(from_id.user_id)
        elif isinstance(from_id, (types.PeerChannel, types.PeerChat)):
            from_chat_id = int(utils.get_peer_id(from_id))
        elif isinstance(from_id, int):
            from_user_id = from_id
    if from_chat_id is None:
        saved_peer = getattr(fwd, "saved_from_peer", None)
        if saved_peer is not None:
            try:
                from_chat_id = int(utils.get_peer_id(saved_peer))
            except Exception:
                from_chat_id = None

    if not origin_type:
        if from_user_id is not None:
            origin_type = "user"
        elif from_name:
            origin_type = "hidden_user"
        elif from_chat_id is not None:
            origin_type = "channel" if direct_msg_id else "chat"
        else:
            origin_type = "unknown"

    return {
        "date": fwd_date,
        "origin_type": origin_type,
        "from_user_id": int(from_user_id) if from_user_id is not None else None,
        "from_chat_id": int(from_chat_id) if from_chat_id is not None else None,
        "direct_msg_id": int(direct_msg_id) if direct_msg_id is not None else None,
        "from_name": str(from_name) if from_name else None,
    }


def _forward_err_text(code: str | None) -> str:
    c = str(code or "unknown").strip() or "unknown"
    zh = MEDIA_REASONS.get(c) or GROUP_ERRORS.get(c) or CONTACT_ERRORS.get(c)
    if zh and zh != c:
        return f"{zh}（{c}）"
    return zh or c


class ForwardsMixin:
    """Native Telegram Forward recognition & automatic WeChat combine/separate forwarding. Mixed into `Bridge`."""

    async def _self_display_name(self) -> str:
        if self._self_wxid:
            if cached := self._known_remark(self._self_wxid):
                return cached
            try:
                ct = await self.wx.contact(self._self_wxid)
                name = str(ct.get("nickname") or ct.get("displayName") or "").strip()
                if name:
                    return name
            except Exception:
                pass
        return "我"

    async def _fwd_sender_name(self, thread_id: str, thread_title: str, msg: dict, self_name: str) -> tuple[str, str]:
        """Return `(ui_label, card_sender_name)` for a stored WeChat message."""
        sender_id = str(msg.get("senderId") or "").strip()
        outgoing = msg.get("direction") == "outgoing" or (bool(self._self_wxid) and sender_id == self._self_wxid)
        if outgoing:
            return "我", (self_name or "我")
        if is_group_id(thread_id) and sender_id:
            name = self.names.get((thread_id, sender_id)) or self._known_remark(sender_id) or ""
            if not name:
                try:
                    for m in await self.wx.group_members(thread_id):
                        uid = str(m.get("id") or m.get("username") or "").strip()
                        if uid:
                            lbl = (
                                str(m.get("remark") or "").strip()
                                or str(m.get("roomDisplayName") or "").strip()
                                or str(m.get("displayName") or "").strip()
                                or str(m.get("nickname") or "").strip()
                            )
                            if lbl and lbl != uid:
                                self.names.setdefault((thread_id, uid), lbl)
                    name = self.names.get((thread_id, sender_id)) or ""
                except Exception:
                    name = ""
            resolved = name or sender_id
            return resolved, resolved
        name = self._known_remark(thread_id) or thread_title or sender_id or thread_id
        return name, name

    def _spawn_mark_read(self, thread_id: str) -> None:
        async def _go() -> None:
            try:
                await self.wx.mark_read(thread_id)
            except Exception:
                pass

        try:
            task = asyncio.create_task(_go())
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        except RuntimeError:
            pass

    def _remember_self_sent_user_msg(self, chat_id: int, msg_id: int) -> None:
        now = time.monotonic()
        exp = now + 120.0
        while self._self_sent_user_msgs:
            oldest = next(iter(self._self_sent_user_msgs))
            if self._self_sent_user_msgs[oldest] <= now or len(self._self_sent_user_msgs) >= 1000:
                self._self_sent_user_msgs.pop(oldest, None)
            else:
                break
        key = (chat_id, int(msg_id))
        self._self_sent_user_msgs[key] = exp
        self._self_sent_user_msgs.move_to_end(key)

    def _consume_self_sent_user_msg(self, chat_id: int, msg: object) -> bool:
        """True if `msg` is a bridge-authored outgoing user message that must not loop back to WeChat."""
        now = time.monotonic()
        msg_id = getattr(msg, "id", None)
        if msg_id is not None:
            key = (chat_id, int(msg_id))
            exp = self._self_sent_user_msgs.get(key)
            if exp is not None:
                if exp > now:
                    return True
                self._self_sent_user_msgs.pop(key, None)

        pending = self._pending_self_user_sends.get(chat_id)
        if not pending or getattr(msg, "fwd_from", None) is not None:
            return False
        pending[:] = [p for p in pending if p["expires"] > now]
        if not pending:
            self._pending_self_user_sends.pop(chat_id, None)
            return False

        raw_media = getattr(msg, "media", None)
        has_media = raw_media is not None and not isinstance(
            raw_media, (types.MessageMediaWebPage, types.MessageMediaEmpty),
        )
        raw_text = getattr(msg, "message", None) or ""
        plain = _strip_html_plain(raw_text)
        urls = _extract_entity_urls(msg)

        for idx, entry in enumerate(pending):
            if entry["has_media"] != has_media:
                continue
            url = entry["url"]
            matched = (
                (bool(url) and (url in urls or url in raw_text))
                or plain == entry["plain"]
                or raw_text.strip() == entry["plain"]
            )
            if matched:
                pending.pop(idx)
                if not pending:
                    self._pending_self_user_sends.pop(chat_id, None)
                if msg_id is not None:
                    self._remember_self_sent_user_msg(chat_id, int(msg_id))
                return True
        return False

    async def _send_as_user_guarded(
        self,
        chat_id: int,
        send_factory,
        *,
        has_media: bool,
        html_text: str = "",
        url: str = "",
    ):
        """Send via `self.user` while suppressing any concurrent/late `UpdateNewMessage` self-echo."""
        entry = {
            "has_media": has_media,
            "plain": _strip_html_plain(html_text),
            "url": url,
            "expires": time.monotonic() + 30.0,
        }
        queue = self._pending_self_user_sends[chat_id]
        queue.append(entry)
        try:
            sent = await send_factory()
        finally:
            if entry in queue:
                queue.remove(entry)
            if not queue and self._pending_self_user_sends.get(chat_id) is queue:
                self._pending_self_user_sends.pop(chat_id, None)
        sent_id = getattr(sent, "id", None)
        if sent_id is not None:
            self._remember_self_sent_user_msg(chat_id, int(sent_id))
        return sent

    async def _contact_nickname(self, wx_id: str) -> str:
        """Prefer a contact's WeChat nickname (matching official WeChat chat-history titles) over local remark."""
        cid = (wx_id or "").strip()
        if not cid:
            return ""
        if cid == "filehelper":
            return "文件传输助手"
        try:
            ct = await self.wx.contact(cid)
            if isinstance(ct, dict):
                nick = str(ct.get("nickname") or ct.get("displayName") or ct.get("remark") or "").strip()
                if nick and nick != cid:
                    return nick
        except Exception:
            pass
        return self._known_remark(cid) or self._link_title(cid) or ""

    async def _build_combine_title(self, src_thread: str, self_name: str = "") -> str:
        """Build an official Chinese WeChat combined chat-history title (`A和B的聊天记录` / `群聊的聊天记录`)."""
        if is_group_id(src_thread):
            return "群聊的聊天记录"
        me = (await self._contact_nickname(self._self_wxid)) if self._self_wxid else ""
        if not me or me == "我":
            me = (self_name or "").strip()
        peer = await self._contact_nickname(src_thread)
        if me and me != "我" and peer and me != peer:
            return f"{me}和{peer}的聊天记录"
        if peer:
            return f"{peer}的聊天记录"
        return "聊天记录"

    def _synthesize_combine_title(self, src_thread: str) -> str:
        if is_group_id(src_thread):
            return "群聊的聊天记录"
        peer = self._known_remark(src_thread) or self._link_title(src_thread) or ""
        return f"{peer}的聊天记录" if peer else "聊天记录"

    async def _deliver_replaced_history_card(
        self,
        chat_id: int,
        dest_id: str,
        src_thread: str,
        entries: list[dict],
        *,
        mode: str,
        ordered_meta: list[dict],
        loc: str,
        srv: str,
        delete_items: list[dict] | None,
        combine_title: str = "",
    ) -> list:
        """Delete temporary native-forward bubbles and directly post the combined/49-19 card in `chat_id`.

        In MTProto user mode (`not self.bot_only`), sends via `self.user` (preferring Bot Inline Mode for a real
        inline URL button, and falling back to direct `self.user` send with a clickable caption link) so the message
        belongs to the user (right-aligned, no bot avatar, no `我（转发）：` prefix).
        In `bot_only` mode, falls back to `self.bot` with an inline button and no legacy `/fwd` prefix.
        """
        wx_msg: dict | None = None
        if loc:
            try:
                wx_msg = await self.wx.message(loc)
            except WeChatError as e:
                log.debug("Forwarded message %s in %s not ready for direct fetch (%s); synthesizing card", loc, dest_id, e.code)
            except Exception as e:
                log.debug("Could not fetch forwarded message %s in %s: %s; synthesizing card", loc, dest_id, e)

        if mode == "separate" and entries and (loc or srv):
            src_msg = entries[0]["wx_msg"]
            src_hid = self.store.find_history_id(
                str(src_msg.get("id") or ""), src_thread, src_msg.get("serverId"),
            )
            src_row = self.store.get_history(src_hid) if src_hid else None
            src_sources = src_row.get("sources") if isinstance(src_row, dict) else None
            if src_sources:
                self.store.save_history_sources(dest_id, wx_msg=loc, wx_server=srv, sources=src_sources)

        msg_id = loc or (f"srv:{dest_id}:{srv}" if srv else "")
        if wx_msg is None:
            if mode == "separate" and entries:
                src_msg = entries[0]["wx_msg"]
                wx_msg = {
                    "id": msg_id,
                    "threadId": dest_id,
                    "serverId": srv or None,
                    "type": APP,
                    "appMessageType": src_msg.get("appMessageType") or APP_FORWARDED,
                    "direction": "outgoing",
                    "body": src_msg.get("body") or "",
                    "chatHistory": src_msg.get("chatHistory"),
                }
            else:
                wx_msg = {
                    "id": msg_id,
                    "threadId": dest_id,
                    "serverId": srv or None,
                    "type": APP,
                    "appMessageType": APP_FORWARDED,
                    "direction": "outgoing",
                    "body": "",
                }

        parsed_hist = self._parse_chat_history(wx_msg)
        if mode == "combine" and not parsed_hist.items and ordered_meta:
            parsed_hist.unavailable = False
            parsed_hist.items = history_items_from_sources(ordered_meta)
        elif mode == "combine" and parsed_hist.items and ordered_meta:
            enrich_history_items_from_sources(parsed_hist.items, ordered_meta)
        if mode == "combine" and (
            not parsed_hist.title
            or parsed_hist.title == "聊天记录"
            or (combine_title and parsed_hist.title.startswith("Chat History for "))
        ):
            parsed_hist.title = combine_title or self._synthesize_combine_title(src_thread)
        if mode == "separate" and not parsed_hist.items and not parsed_hist.description and entries:
            src_parsed = self._parse_chat_history(entries[0]["wx_msg"])
            if src_parsed.items or src_parsed.description:
                parsed_hist = src_parsed

        history_url = self._history_link(wx_msg)
        label = f"📜 查看聊天记录（{len(parsed_hist.items)} 条）" if parsed_hist.items else "📜 查看聊天记录"
        link_html = f'<a href="{_esc(history_url)}"><b>{_esc(label)}</b></a>' if history_url else ""

        card_png: bytes | None = None
        if history_url and self.cfg.bridge.link_card_images and not parsed_hist.unavailable:
            card_png = await asyncio.to_thread(
                cards.render_chat_history_card,
                title=replace_wx_emojis(parsed_hist.title),
                preview_lines=parsed_hist.preview_lines(max_items=4),
                item_count=len(parsed_hist.items),
            )
            self._schedule_card_cache_clear()

        if delete_items:
            await self._delete_tg_msgs(chat_id, delete_items)

        top = self._topic_for(chat_id, dest_id)
        silent = self.cfg.bridge.outgoing_silent
        user_client = getattr(self, "user", None)
        use_user = (
            not self.bot_only
            and user_client is not None
            and hasattr(user_client, "send_file")
            and hasattr(user_client, "send_message")
        )

        sent_msgs: list = []
        sent_by_user = False
        hist_buttons = self._history_buttons(wx_msg, parsed_hist)
        card_title = replace_wx_emojis(parsed_hist.title) or "聊天记录"

        if use_user:
            sent_by_user = True
            inline_sent = False
            if hist_buttons:
                if card_png:
                    inline_sent, first_inline = await self._send_user_inline_card(
                        chat_id,
                        card_png=card_png,
                        caption_html="",
                        buttons=hist_buttons,
                        title=card_title,
                        reply_to=top,
                        silent=silent,
                        file_name="chat-history-card.png",
                    )
                    if inline_sent and first_inline is not None:
                        sent_msgs.append(first_inline)
                else:
                    parts = _chunks(format_chat_history_compact(parsed_hist))
                    if len(parts) == 1:
                        inline_sent, first_inline = await self._send_user_inline_card(
                            chat_id,
                            card_png=None,
                            caption_html=parts[0],
                            buttons=hist_buttons,
                            title=card_title,
                            reply_to=top,
                            silent=silent,
                        )
                        if inline_sent and first_inline is not None:
                            sent_msgs.append(first_inline)
            if not inline_sent and card_png:
                card_media = Media(card_png, "image/png", "chat-history-card.png")
                try:
                    cap_parts = _chunks(link_html, TG_CAPTION_LIMIT, rest_size=TG_TEXT_LIMIT) if link_html else [""]
                    kw_u = dict(
                        caption=cap_parts[0] or None,
                        parse_mode="html",
                        reply_to=top,
                        silent=silent,
                        force_document=False,
                    )
                    try:
                        first_card = await self._send_as_user_guarded(
                            chat_id,
                            lambda f=card_media.tg_file(), kw=kw_u: user_client.send_file(chat_id, f, **kw),
                            has_media=True,
                            html_text=cap_parts[0],
                            url=history_url or "",
                        )
                        sent_msgs.append(first_card)
                        for extra in cap_parts[1:]:
                            sent_msgs.append(await self._send_as_user_guarded(
                                chat_id,
                                lambda p=extra: user_client.send_message(
                                    chat_id, p, parse_mode="html", reply_to=top, silent=silent, link_preview=False,
                                ),
                                has_media=False,
                                html_text=extra,
                                url=history_url or "",
                            ))
                    except errors.RPCError as e:
                        if _dead_chat(e) or _topic_gone(e):
                            raise
                        log.info("Telegram refused user-sent chat-history card photo (%s); falling back to text", e)
                finally:
                    card_media.close()
            if not inline_sent and not sent_msgs:
                if history_url:
                    parts = _chunks(f"{format_chat_history_compact(parsed_hist)}\n{link_html}")
                else:
                    parts = format_chat_history_chunks(parsed_hist, header="", prefix="")
                for part in parts:
                    sent_msgs.append(await self._send_as_user_guarded(
                        chat_id,
                        lambda p=part: user_client.send_message(
                            chat_id, p, parse_mode="html", reply_to=top, silent=silent, link_preview=False,
                        ),
                        has_media=False,
                        html_text=part,
                        url=history_url or "",
                    ))
        else:
            if card_png:
                card_media = Media(card_png, "image/png", "chat-history-card.png")
                try:
                    kw_b = dict(
                        caption=None,
                        parse_mode="html",
                        reply_to=top,
                        silent=silent,
                        force_document=False,
                        buttons=hist_buttons,
                    )
                    try:
                        sent_msgs.append(await self.bot.send_file(chat_id, card_media.tg_file(), **kw_b))
                    except BotApiFileTooBigError:
                        log.info("Chat-history card photo exceeded Bot API size limit; falling back to text")
                    except errors.RPCError as e:
                        if _dead_chat(e) or _topic_gone(e):
                            raise
                        if hist_buttons and link_html:
                            kw_b["buttons"] = None
                            kw_b["caption"] = link_html
                            try:
                                sent_msgs.append(await self.bot.send_file(chat_id, card_media.tg_file(), **kw_b))
                            except errors.RPCError as e2:
                                if _dead_chat(e2) or _topic_gone(e2):
                                    raise
                                log.info("Telegram refused bot chat-history card photo (%s); falling back to text", e2)
                        else:
                            log.info("Telegram refused bot chat-history card photo (%s); falling back to text", e)
                finally:
                    card_media.close()
            if not sent_msgs:
                if hist_buttons:
                    parts = _chunks(format_chat_history_compact(parsed_hist))
                else:
                    parts = format_chat_history_chunks(parsed_hist, header="", prefix="")
                try:
                    for idx, part in enumerate(parts):
                        sent_msgs.append(await self.bot.send_message(
                            chat_id, part, parse_mode="html", silent=silent, reply_to=top,
                            buttons=hist_buttons if (hist_buttons and idx == len(parts) - 1) else None,
                            link_preview=False,
                        ))
                except errors.RPCError as e:
                    if _dead_chat(e) or _topic_gone(e) or not hist_buttons:
                        raise
                    sent_msgs.clear()
                    fb_parts = format_chat_history_chunks(parsed_hist, header="", prefix="")
                    for part in fb_parts:
                        sent_msgs.append(await self.bot.send_message(
                            chat_id, part, parse_mode="html", silent=silent, reply_to=top, link_preview=False,
                        ))

        res_like = {"serverId": srv or None, "localMessageId": loc or None}
        for m in sent_msgs:
            if sent_by_user:
                self._pair_tg_user_msg(chat_id, _tg_msg_fingerprint(m), user_id=m.id)
                self._record_send(chat_id, m.id, dest_id, res_like, tg_msg_obj=m)
            else:
                if srv:
                    self.store.add_sent(dest_id, srv)
                self.store.map_message(chat_id, "bot", m.id, dest_id, loc or None, srv or None)
                if chat_id < -1000000000000:
                    self.store.map_message(chat_id, "user", m.id, dest_id, loc or None, srv or None)
                self._index_tg_fwd_msg(chat_id, "bot", m, dest_id, loc or None, srv or None, sender_kind="bot")
                if not self.bot_only:
                    self._pair(chat_id, _fingerprint(m), bot=(dest_id, loc or None, srv or None))
        return sent_msgs

    def _index_tg_fwd_msg(
        self,
        chat_id: int,
        side: str,
        tg_msg_obj: object,
        wx_thread: str,
        wx_msg: str | None,
        wx_server: str | None,
        *,
        sender_kind: str,
    ) -> None:
        """Record fingerprint metadata for a bridged Telegram message so native Telegram Forwards resolve back to WeChat."""
        tg_msg_id = getattr(tg_msg_obj, "id", None)
        if tg_msg_id is None:
            return
        tg_date = _extract_tg_msg_date(tg_msg_obj)
        if tg_date <= 0:
            return
        media_uid = _extract_tg_media_uid(tg_msg_obj)
        text_hash = _normalize_fwd_text_hash(getattr(tg_msg_obj, "message", None))
        if not (media_uid or text_hash):
            return
        self.store.index_tg_forward(
            chat_id, side, int(tg_msg_id),
            tg_date=tg_date,
            sender_kind=sender_kind,
            media_uid=media_uid,
            text_hash=text_hash,
            wx_thread=wx_thread,
            wx_msg=wx_msg,
            wx_server=wx_server,
        )

    def _lookup_native_fwd_candidates(self, msg: object) -> list[tuple[int, int, str, str | None, str | None]]:
        """Resolve a natively-forwarded Telegram message to candidate `(src_chat, src_tg_msg, wx_thread, wx_msg, wx_server)`."""
        info = _extract_tg_fwd_info(msg)
        if not info:
            return []

        # Tier 0: direct source chat + message id (channel posts / Saved Messages forwards)
        if info["from_chat_id"] is not None and info["direct_msg_id"] is not None:
            for side in ("bot", "user"):
                entry = self.store.wx_entry_for_tg(info["from_chat_id"], info["direct_msg_id"], side=side)
                if entry:
                    return [(info["from_chat_id"], info["direct_msg_id"], entry[0], entry[1], entry[2])]

        if info["date"] <= 0:
            return []

        otype = info["origin_type"]
        bot_id = getattr(getattr(self, "bot_me", None), "id", None)
        owner_id = getattr(self, "owner_id", None)

        if otype == "user":
            uid = info["from_user_id"]
            if uid is None:
                return []
            if bot_id is not None and uid == bot_id:
                sender_kind = "bot"
            elif owner_id is not None and uid == owner_id:
                sender_kind = "user"
            else:
                # Forwarded from an unrelated Telegram user: never hijack as a WeChat forward.
                return []
        elif otype == "hidden_user":
            # Bots cannot enable forward-privacy hiding; only human user messages appear as hidden_user.
            sender_kind = "user"
        else:
            # External Telegram channel or non-bridged chat.
            return []

        return self.store.lookup_native_forward(
            tg_date=info["date"],
            sender_kind=sender_kind,
            media_uid=_extract_tg_media_uid(msg),
            text_hash=_normalize_fwd_text_hash(getattr(msg, "message", None)),
        )

    async def _delete_tg_msgs(self, chat_id: int, items: list[dict]) -> None:
        """Quietly delete temporary natively-forwarded Telegram messages once collapsed into a combined card."""
        if not items:
            return
        user_ids = [int(it["msg"].id) for it in items if getattr(it.get("msg"), "id", None) is not None]
        if not self.bot_only and user_ids:
            user_client = getattr(self, "user", None)
            if user_client is not None and hasattr(user_client, "delete_messages"):
                try:
                    await user_client.delete_messages(chat_id, user_ids)
                    return
                except Exception as e:
                    log.debug("Could not delete forwarded TG messages %s via user client in %s: %s", user_ids, chat_id, e)
        bot_ids: list[int] = []
        for it in items:
            bid = it.get("bot_msg_id")
            if bid is None and (self.bot_only or chat_id < -1000000000000):
                bid = getattr(it.get("msg"), "id", None)
            if bid is not None:
                bot_ids.append(int(bid))
        if bot_ids:
            try:
                await self.bot.delete_messages(chat_id, bot_ids)
            except Exception as e:
                log.info("Could not auto-delete forwarded TG messages %s in %s: %s", bot_ids, chat_id, e)

    async def _maybe_intercept_native_forward(
        self,
        event,
        chat_id: int,
        thread_id: str,
        msg,
        *,
        is_topic: bool,
        noun: str,
        tg_side: str,
    ) -> bool:
        """Intercept a natively-forwarded Telegram message when it matches a bridged WeChat message.

        Multiple bridged messages forwarded together are debounced into one batch and auto-combined (`49/19`).
        Unmatched (external Telegram) forwards return `False` immediately for normal Telegram -> WeChat sending.
        """
        if not self.wx_ready:
            return False
        info = _extract_tg_fwd_info(msg)
        if not info:
            return False
        candidates = self._lookup_native_fwd_candidates(msg)
        recover_kind = ""
        if not candidates:
            bot_id = getattr(getattr(self, "bot_me", None), "id", None)
            owner_id = getattr(self, "owner_id", None)
            if info["date"] > 0:
                if info["origin_type"] == "user" and bot_id is not None and info["from_user_id"] == bot_id:
                    recover_kind = "bot"
                elif info["origin_type"] == "hidden_user" or (
                    info["origin_type"] == "user" and owner_id is not None and info["from_user_id"] == owner_id
                ):
                    recover_kind = "user"
            if not recover_kind:
                return False

        key = (chat_id, thread_id)
        bot_mid = await self._bot_reply_id(chat_id, msg.id, wait=False)
        item = {
            "event": event,
            "msg": msg,
            "bot_msg_id": bot_mid,
            "candidates": candidates,
            "fwd_info": info,
            "recover_kind": recover_kind,
            "is_topic": is_topic,
            "noun": noun,
            "tg_side": tg_side,
        }
        now = time.monotonic()
        batch = self._native_fwd_batches.get(key)
        if batch is None:
            batch = {"items": [], "started_at": now, "timer": None}
            self._native_fwd_batches[key] = batch
        batch["items"].append(item)

        old_timer = batch.get("timer")
        if old_timer is not None and not old_timer.done():
            old_timer.cancel()
        batch["timer"] = None

        if len(batch["items"]) >= FWD_MAX_ITEMS:
            self._spawn_native_fwd_flush(key, batch)
            return True

        debounce = max(0.0, float(getattr(self, "_native_fwd_debounce", 0.4)))
        max_wait = max(debounce, float(getattr(self, "_native_fwd_max_wait", 3.5)))
        remaining = max(0.0, max_wait - (now - batch["started_at"]))
        delay = min(debounce, remaining)

        async def _delayed(b: dict = batch, d: float = delay) -> None:
            try:
                if d > 0:
                    await asyncio.sleep(d)
                if self._native_fwd_batches.get(key) is b:
                    self._native_fwd_batches.pop(key, None)
                    b["timer"] = None
                    await self._run_native_fwd_batch_serialized(key, b)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Native Telegram forward batch failed for %s -> %s", chat_id, thread_id)

        timer = asyncio.create_task(_delayed())
        batch["timer"] = timer
        self._bg_tasks.add(timer)
        timer.add_done_callback(self._bg_tasks.discard)
        return True

    def _spawn_native_fwd_flush(self, key: tuple[int, str], batch: dict) -> asyncio.Task:
        if self._native_fwd_batches.get(key) is batch:
            self._native_fwd_batches.pop(key, None)
        old_timer = batch.get("timer")
        if old_timer is not None and not old_timer.done():
            old_timer.cancel()
        batch["timer"] = None
        return self._spawn_bg(self._run_native_fwd_batch_serialized(key, batch))

    async def _flush_pending_native_fwd(self, chat_id: int, thread_id: str) -> None:
        """Flush any buffered or in-flight native-forward batch for `(chat_id, thread_id)` before sending new messages."""
        key = (chat_id, thread_id)
        batch = self._native_fwd_batches.pop(key, None)
        if batch is not None:
            old_timer = batch.get("timer")
            if old_timer is not None and not old_timer.done():
                old_timer.cancel()
            batch["timer"] = None
            await self._run_native_fwd_batch_serialized(key, batch)
            return
        inflight = self._native_fwd_inflight.get(key)
        if inflight is not None and not inflight.done():
            await asyncio.shield(inflight)

    async def _run_native_fwd_batch_serialized(self, key: tuple[int, str], batch: dict) -> None:
        prev = self._native_fwd_inflight.get(key)
        task = asyncio.current_task()
        if task is not None:
            self._native_fwd_inflight[key] = task
        try:
            if prev is not None and prev is not task and not prev.done():
                try:
                    await prev
                except Exception:
                    pass
            await self._flush_native_fwd_batch(key[0], key[1], batch)
        finally:
            if self._native_fwd_inflight.get(key) is task:
                self._native_fwd_inflight.pop(key, None)

    async def _build_fwd_entry_meta(
        self,
        src_thread: str,
        wx_msg: dict,
        self_name: str,
        *,
        fallback_ts: int = 0,
    ) -> dict:
        src_title = self._link_title(src_thread) or src_thread
        ui_sender, card_sender = await self._fwd_sender_name(src_thread, src_title, wx_msg, self_name)
        summary_txt = replace_wx_emojis(quote_msg_summary(wx_msg)).strip()
        one_line = " ".join(summary_txt.split()) or "[消息]"
        created = (
            wx_msg.get("createdAt")
            or wx_msg.get("sentAt")
            or wx_msg.get("timestamp")
            or wx_msg.get("createTime")
            or (fallback_ts if fallback_ts > 0 else None)
        )
        raw_sender = str(wx_msg.get("senderId") or "").strip()
        if not raw_sender:
            if wx_msg.get("direction") == "outgoing":
                raw_sender = self._self_wxid or ""
            elif src_thread and not is_group_id(src_thread):
                raw_sender = src_thread
        meta: dict = {
            "id": str(wx_msg["id"]),
            "serverId": Store._norm_id(wx_msg.get("serverId")) or "",
            "threadId": src_thread,
            "senderId": raw_sender,
            "uiSender": ui_sender,
            "senderName": card_sender,
            "preview": one_line,
            "combinable": can_combine_message(wx_msg),
            "type": wx_msg.get("type"),
            "appMessageType": wx_msg.get("appMessageType"),
            "createdAt": created,
        }
        if wx_msg.get("type") == APP and wx_msg.get("appMessageType") == APP_CHANNELS:
            if ch_meta := extract_channels_meta(wx_msg):
                meta["channels"] = ch_meta
        return meta

    async def _fallback_send_native_items(self, chat_id: int, thread_id: str, items: list[dict]) -> None:
        for it in items:
            await self._send_tg_to_wx(
                chat_id, thread_id, it["msg"],
                tg_side=it["tg_side"],
            )

    async def _recover_unmatched_native_fwd_items(
        self,
        items: list[dict],
        *,
        dominant_thread: str,
        dest_thread_id: str,
        used_wx_ids: set[str],
    ) -> dict[int, tuple[str, dict]]:
        """Recover unmatched bot/owner native forwards (e.g. pre-index history or U+2005 text drift) from WeChat.

        When a multi-select forward mixes older/unindexed bridged messages with indexed siblings, sibling items
        identify the exact source `dominant_thread`. For an all-unindexed batch of bot-relayed group messages,
        the bot's `Sender：` header narrows candidate threads via `self.names`. Never scans arbitrary threads for
        unmatched user-origin forwards so external Telegram Saved-Messages forwards are never hijacked.
        """
        unmatched_indices = [i for i, it in enumerate(items) if not it["candidates"] and it.get("recover_kind")]
        if not unmatched_indices:
            return {}

        cand_threads: list[str] = []
        if dominant_thread:
            cand_threads.append(dominant_thread)
        else:
            multi_counts: Counter[str] = Counter()
            for it in items:
                for cand in it["candidates"]:
                    multi_counts[cand[2]] += 1
            for tid, _ in multi_counts.most_common(3):
                if tid and tid not in cand_threads:
                    cand_threads.append(tid)
            if not cand_threads:
                name_scores: Counter[str] = Counter()
                for idx in unmatched_indices:
                    it = items[idx]
                    if it.get("recover_kind") != "bot":
                        continue
                    sender_hint, _, is_phone_out = _strip_bot_fwd_header(getattr(it["msg"], "message", None))
                    if not sender_hint or is_phone_out:
                        continue
                    for (tid, _uid), lbl in list(self.names.items()):
                        if is_group_id(tid) and lbl == sender_hint:
                            name_scores[tid] += 1
                for tid, _ in name_scores.most_common(3):
                    if tid not in cand_threads:
                        cand_threads.append(tid)
        if not cand_threads:
            return {}

        min_fwd_date = min(
            (int((items[i].get("fwd_info") or {}).get("date") or 0) for i in unmatched_indices),
            default=0,
        )
        stop_before = (min_fwd_date - 600) if min_fwd_date > 600 else None
        recovered: dict[int, tuple[str, dict]] = {}
        remaining = list(unmatched_indices)

        for tid in cand_threads[:3]:
            if not remaining:
                break
            try:
                thread_msgs = await self.wx.thread_messages_recent(
                    tid, limit=200, max_pages=5, stop_before_ts=stop_before,
                )
            except Exception:
                continue
            if not thread_msgs:
                continue

            is_grp = is_group_id(tid)
            prepared: list[tuple[dict, int, bool, str, str, str]] = []
            for m in thread_msgs:
                if not isinstance(m, dict) or not str(m.get("id") or "").strip():
                    continue
                if not can_forward_message(m):
                    continue
                mts = _parse_msg_ts(m.get("createdAt") or m.get("sentAt") or m.get("timestamp") or m.get("createTime"))
                if mts <= 0:
                    continue
                msender = str(m.get("senderId") or "").strip()
                mout = m.get("direction") == "outgoing" or (bool(self._self_wxid) and msender == self._self_wxid)
                wx_norm = ""
                wx_fname = ""
                mt = m.get("type")
                msub = m.get("appMessageType")
                if mt == TEXT or (mt == APP and msub == APP_QUOTE):
                    wx_norm = _norm_match_text(_normalize_wx_text(m.get("body")))
                elif mt == APP and msub in APP_FILE_TYPES:
                    link = m.get("link") if isinstance(m.get("link"), dict) else {}
                    wx_fname = str(link.get("title") or m.get("body") or "").strip()
                prepared.append((m, mts, mout, msender, wx_norm, wx_fname))
            if not prepared:
                continue

            still_remaining: list[int] = []
            for idx in remaining:
                it = items[idx]
                msg = it["msg"]
                rkind = it.get("recover_kind") or ""
                fwd_date = int((it.get("fwd_info") or {}).get("date") or 0)
                if fwd_date <= 0:
                    still_remaining.append(idx)
                    continue
                raw_text = getattr(msg, "message", None) or ""
                media_kind, tg_fname = _classify_tg_fwd_media(msg)
                sender_hint, stripped_body, is_phone_out = (
                    _strip_bot_fwd_header(raw_text) if rkind == "bot" else ("", raw_text, False)
                )
                norm_raw = _norm_match_text(raw_text)
                norm_stripped = _norm_match_text(stripped_body)
                if rkind == "user":
                    want_out = True
                    text_cands = [norm_raw] if norm_raw else []
                elif is_phone_out:
                    want_out = True
                    text_cands = [norm_stripped] if norm_stripped else []
                else:
                    want_out = False
                    if is_grp:
                        text_cands = [t for t in dict.fromkeys((norm_stripped, norm_raw)) if t]
                    else:
                        text_cands = [norm_raw] if norm_raw else []

                matches: list[tuple[int, dict]] = []
                for m, mts, mout, msender, wx_norm, wx_fname in prepared:
                    wid = str(m["id"])
                    if wid in used_wx_ids:
                        continue
                    if mout != want_out:
                        continue
                    delta = abs(mts - fwd_date)
                    mt = m.get("type")
                    msub = m.get("appMessageType")
                    if not media_kind:
                        if not (mt == TEXT or (mt == APP and msub == APP_QUOTE)):
                            continue
                        if not wx_norm or not text_cands:
                            continue
                        max_delta = 600 if len(wx_norm) >= 6 else 120
                        if delta > max_delta:
                            continue
                        matched_text = wx_norm in text_cands
                        if not matched_text and mt == APP and msub == APP_QUOTE and len(wx_norm) >= 2:
                            matched_text = any(tc.endswith("\n" + wx_norm) for tc in text_cands)
                        if matched_text:
                            matches.append((delta, m))
                    elif media_kind == "file":
                        if not (mt == APP and msub in APP_FILE_TYPES):
                            continue
                        if delta > 300 or not tg_fname or not wx_fname:
                            continue
                        if tg_fname == wx_fname:
                            matches.append((delta, m))
                    else:
                        if delta > 30:
                            continue
                        if media_kind == "image" and mt != IMAGE:
                            continue
                        if media_kind == "video" and mt != VIDEO:
                            continue
                        if media_kind == "sticker" and not is_sticker_message(m):
                            continue
                        if media_kind == "location" and mt != LOCATION:
                            continue
                        if is_grp and sender_hint and not want_out and msender:
                            known_name = self.names.get((tid, msender)) or ""
                            if known_name and known_name != sender_hint:
                                continue
                        matches.append((delta, m))

                if not matches:
                    still_remaining.append(idx)
                    continue
                if media_kind in ("image", "video", "sticker", "location"):
                    # Media-only matches have no unique body/filename: require uniqueness across the whole 30s window.
                    if len(matches) == 1:
                        chosen_m = matches[0][1]
                        used_wx_ids.add(str(chosen_m["id"]))
                        recovered[idx] = (tid, chosen_m)
                    else:
                        still_remaining.append(idx)
                else:
                    min_delta = min(d for d, _ in matches)
                    best = [m for d, m in matches if d == min_delta]
                    if len(best) == 1:
                        chosen_m = best[0]
                        used_wx_ids.add(str(chosen_m["id"]))
                        recovered[idx] = (tid, chosen_m)
                    else:
                        still_remaining.append(idx)
            remaining = still_remaining

        return recovered

    async def _flush_native_fwd_batch(self, chat_id: int, dest_thread_id: str, batch: dict) -> None:
        items: list[dict] = batch.get("items") or []
        if not items:
            return

        # 1) Disambiguate multi-candidate items using unambiguous siblings in the same forward batch.
        unambig_threads = Counter(
            it["candidates"][0][2] for it in items if len(it["candidates"]) == 1
        )
        dominant_thread = unambig_threads.most_common(1)[0][0] if unambig_threads else ""

        # Pass 1: resolve items matched in `tg_fwd_index` so sibling thread & claimed WeChat IDs are known.
        pre_resolved: dict[int, tuple[str, dict]] = {}
        used_wx_ids: set[str] = set()
        for idx, it in enumerate(items):
            cands = it["candidates"]
            if not cands:
                continue
            chosen = None
            if len(cands) == 1:
                chosen = cands[0]
            elif dominant_thread:
                filtered = [c for c in cands if c[2] == dominant_thread]
                if len(filtered) == 1:
                    chosen = filtered[0]
            if chosen is None:
                log.info(
                    "Native Telegram forward msg %s in %s had ambiguous candidates (%d, dominant=%s); falling back",
                    getattr(it.get("msg"), "id", None), chat_id, len(cands), dominant_thread or "-",
                )
                continue

            src_chat, src_tg_msg, src_thread, r_wx_msg, r_server = chosen
            wx_mid = await self._resolve_wx_msg_id(src_chat, src_tg_msg, src_thread, r_wx_msg, r_server)
            wx_msg_obj = None
            wx_fetch_err = ""
            if wx_mid:
                try:
                    wx_msg_obj = await self.wx.message(wx_mid)
                except WeChatError as e:
                    wx_fetch_err = e.code
                    wx_msg_obj = None
            if not wx_msg_obj or not can_forward_message(wx_msg_obj):
                reason = (
                    "wx_mid_unresolved"
                    if not wx_mid
                    else (
                        f"wx_fetch_failed:{wx_fetch_err or 'unknown'}"
                        if not wx_msg_obj
                        else f"unforwardable_type:{wx_msg_obj.get('type')}/{wx_msg_obj.get('appMessageType')}"
                    )
                )
                log.info(
                    "Native Telegram forward msg %s -> %s fell back (%s, wx_mid=%s)",
                    getattr(it.get("msg"), "id", None), dest_thread_id, reason, wx_mid or "-",
                )
                continue

            pre_resolved[idx] = (src_thread, wx_msg_obj)
            used_wx_ids.add(str(wx_msg_obj["id"]))

        # Pass 2: recover any unindexed bot/owner messages (e.g. pre-index history or U+2005 drift) from source thread.
        recovered = await self._recover_unmatched_native_fwd_items(
            items,
            dominant_thread=dominant_thread,
            dest_thread_id=dest_thread_id,
            used_wx_ids=used_wx_ids,
        )

        resolved_seq: list[tuple[str, object]] = []  # ("wx", {src_thread, wx_msg, tg_items}) | ("fallback", item)
        seen_wx_entries: dict[str, dict] = {}
        for idx, it in enumerate(items):
            hit = pre_resolved.get(idx) or recovered.get(idx)
            if hit is None:
                if not it["candidates"]:
                    info = it.get("fwd_info") or {}
                    log.info(
                        "Native Telegram forward msg %s in %s missed tg_fwd_index "
                        "(origin=%s from_user=%s date=%s media=%s has_text=%s); falling back",
                        getattr(it.get("msg"), "id", None),
                        chat_id,
                        info.get("origin_type") or "-",
                        info.get("from_user_id"),
                        info.get("date") or 0,
                        _extract_tg_media_uid(it.get("msg")) or "-",
                        bool(_normalize_fwd_text_hash(getattr(it.get("msg"), "message", None))),
                    )
                resolved_seq.append(("fallback", it))
                continue

            src_thread, wx_msg_obj = hit
            wid = str(wx_msg_obj["id"])
            if wid in seen_wx_entries:
                # Duplicate chunk of the same split WeChat message: track TG bubble for cleanup, don't duplicate on WeChat.
                seen_wx_entries[wid]["tg_items"].append(it)
                continue
            entry = {"src_thread": src_thread, "wx_msg": wx_msg_obj, "tg_items": [it]}
            seen_wx_entries[wid] = entry
            resolved_seq.append(("wx", entry))

        # 2) Group contiguous forwardable items from the same source thread while preserving exact relative order.
        segments: list[tuple[str, object]] = []
        for kind, obj in resolved_seq:
            if kind == "fallback":
                segments.append(("fallback", obj))
            else:
                entry = obj
                if segments and segments[-1][0] == "wx" and segments[-1][1]["src_thread"] == entry["src_thread"]:
                    segments[-1][1]["entries"].append(entry)
                else:
                    segments.append(("wx", {"src_thread": entry["src_thread"], "entries": [entry]}))

        for seg_kind, seg in segments:
            if seg_kind == "fallback":
                await self._fallback_send_native_items(chat_id, dest_thread_id, [seg])
            else:
                await self._execute_native_fwd_segment(
                    chat_id, dest_thread_id, seg["src_thread"], seg["entries"],
                )

    async def _execute_native_fwd_segment(
        self,
        chat_id: int,
        dest_id: str,
        src_thread: str,
        entries: list[dict],
    ) -> None:
        if not entries:
            return
        entries = entries[:FWD_MAX_ITEMS]
        tg_items = [it for e in entries for it in e["tg_items"]]
        msg_ids = [str(e["wx_msg"]["id"]) for e in entries]
        combinable = all(can_combine_message(e["wx_msg"]) for e in entries)
        mode = "combine" if (len(entries) >= 2 and combinable) else "separate"
        is_single_history_card = (
            mode == "separate"
            and len(entries) == 1
            and entries[0]["wx_msg"].get("type") == APP
            and entries[0]["wx_msg"].get("appMessageType") in (APP_FORWARDED, APP_BIG_XML)
            and self.web_app is not None
        )
        should_replace_tg = mode == "combine" or is_single_history_card

        ordered_meta: list[dict] = []
        combine_title: str | None = None
        if mode == "combine":
            for e in entries:
                wm = e["wx_msg"]
                if wm.get("direction") == "outgoing":
                    self._note_self_id(wm.get("senderId"), src_thread)
            self_name = await self._self_display_name()
            combine_title = await self._build_combine_title(src_thread, self_name)
            for e in entries:
                fb_info = _extract_tg_fwd_info(e["tg_items"][0]["msg"]) if e.get("tg_items") else None
                fb_ts = int(fb_info.get("date") or 0) if isinstance(fb_info, dict) else 0
                ordered_meta.append(await self._build_fwd_entry_meta(src_thread, e["wx_msg"], self_name, fallback_ts=fb_ts))

        first_tg_id = tg_items[0]["msg"].id
        sig = _digest(dest_id, mode, ",".join(msg_ids), first_tg_id)
        key = f"tg-nfwd-{chat_id}-{first_tg_id}-{sig}"

        self.pending_sends[dest_id] += 1
        deliver_step: tuple[str, str] | None = None
        guarded_loc = ""
        fallback_all = False
        err_report = ""
        settled_ok = False
        try:
            async def _invoke_forward(req_mode: str, req_key: str, req_title: str | None):
                try:
                    return await self.wx.forward_messages(
                        dest_id, msg_ids, req_mode, req_key, source_thread_id=src_thread, title=req_title,
                    ), None
                except WeChatError as e:
                    return None, e

            op, req_err = await _invoke_forward(mode, key, combine_title)
            if mode == "combine":
                retry_sep = False
                if req_err is not None and req_err.code == "unsupported_combine_message_type":
                    retry_sep = True
                elif isinstance(op, dict):
                    st0 = str(op.get("state") or "unknown")
                    res0 = op.get("result") if isinstance(op.get("result"), dict) else {}
                    err0 = op.get("error") if isinstance(op.get("error"), dict) else {}
                    items0 = [x for x in (res0.get("items") or []) if isinstance(x, dict)]
                    c0 = str(
                        res0.get("code")
                        or op.get("reason")
                        or err0.get("code")
                        or next((it.get("errorCode") for it in items0 if it.get("errorCode")), "")
                        or st0
                    )
                    if (
                        st0 in ("failed", "cancelled", "rejected", "expired")
                        and not res0.get("partial")
                        and c0 == "unsupported_combine_message_type"
                    ):
                        retry_sep = True
                if retry_sep:
                    log.info(
                        "Native combine forward %s -> %s unsupported for combine; retrying in separate mode",
                        msg_ids, dest_id,
                    )
                    mode = "separate"
                    should_replace_tg = False
                    combine_title = None
                    ordered_meta = []
                    op, req_err = await _invoke_forward(mode, key + "-sep", None)

            if req_err is not None:
                if req_err.status in (404, 405) or (400 <= req_err.status < 500 and req_err.status not in (408, 429)):
                    log.info("Native Telegram forward %s -> %s fell back to regular send (%s)",
                             msg_ids, dest_id, req_err.code)
                    fallback_all = True
                else:
                    err_report = f"转发到微信失败：{_forward_err_text(req_err.code)}"
                op = None

            if isinstance(op, dict):
                state = str(op.get("state") or "unknown")
                res = op.get("result") if isinstance(op.get("result"), dict) else {}
                err = op.get("error") if isinstance(op.get("error"), dict) else {}
                partial = bool(res.get("partial"))
                items_out = [x for x in (res.get("items") or []) if isinstance(x, dict)]
                code = str(
                    res.get("code")
                    or op.get("reason")
                    or err.get("code")
                    or next((it.get("errorCode") for it in items_out if it.get("errorCode")), "")
                    or state
                )

                if state in OP_OK and not partial:
                    settled_ok = True
                    if should_replace_tg:
                        first_loc = ""
                        first_srv = ""
                        chosen_loc = ""
                        chosen_srv = ""
                        for step in items_out:
                            if step.get("state") not in (None, "", "accepted"):
                                continue
                            srv = Store._norm_id(step.get("serverId")) or ""
                            loc = Store._norm_id(step.get("localMessageId")) or ""
                            if srv:
                                self.store.add_sent(dest_id, srv)
                            if not first_loc and loc:
                                first_loc = loc
                            if not first_srv and srv:
                                first_srv = srv
                            if mode == "combine" and step.get("kind") == "combined_record" and (loc or srv):
                                chosen_loc, chosen_srv = loc, srv
                        target_loc = chosen_loc or first_loc
                        target_srv = chosen_srv or first_srv
                        if target_loc:
                            self._delivering_wx_msgs.add(target_loc)
                            guarded_loc = target_loc
                        if mode == "combine" and (target_loc or target_srv):
                            self.store.save_history_sources(
                                dest_id, wx_msg=target_loc, wx_server=target_srv, sources=ordered_meta,
                            )
                        if target_loc or target_srv:
                            deliver_step = (target_loc, target_srv)
                    else:
                        # Keep the user's natively-forwarded Telegram bubble(s): suppress echo & map for quote/recall.
                        accepted_steps = [s for s in items_out if s.get("state") in (None, "", "accepted")]
                        by_src: dict[str, dict] = {}
                        for step in accepted_steps:
                            for sid in (step.get("sourceMessageIds") or []):
                                by_src.setdefault(str(sid), step)
                        for idx, e in enumerate(entries):
                            step = by_src.get(str(e["wx_msg"]["id"])) or (
                                accepted_steps[idx] if idx < len(accepted_steps) else None
                            )
                            if not step:
                                continue
                            res_like = {
                                "serverId": step.get("serverId"),
                                "localMessageId": step.get("localMessageId"),
                            }
                            for it in e["tg_items"]:
                                self._record_send(
                                    chat_id, it["msg"].id, dest_id, res_like, tg_msg_obj=it["msg"],
                                )
                elif state in ("failed", "cancelled", "rejected", "expired") and not partial:
                    if code in _FALLBACK_FORWARD_CODES:
                        fallback_all = True
                    else:
                        err_report = f"转发到微信失败：{_forward_err_text(code)}"
                else:
                    # Partial or needs_review: preserve accepted outputs and warn user.
                    first_loc = ""
                    first_srv = ""
                    chosen_loc = ""
                    chosen_srv = ""
                    for step in items_out:
                        if step.get("state") != "accepted":
                            continue
                        srv = Store._norm_id(step.get("serverId")) or ""
                        loc = Store._norm_id(step.get("localMessageId")) or ""
                        if srv:
                            self.store.add_sent(dest_id, srv)
                        if should_replace_tg:
                            if not first_loc and loc:
                                first_loc = loc
                            if not first_srv and srv:
                                first_srv = srv
                            if mode == "combine" and step.get("kind") == "combined_record" and (loc or srv):
                                chosen_loc, chosen_srv = loc, srv
                    if should_replace_tg:
                        target_loc = chosen_loc or first_loc
                        target_srv = chosen_srv or first_srv
                        if target_loc:
                            self._delivering_wx_msgs.add(target_loc)
                            guarded_loc = target_loc
                        if mode == "combine" and (target_loc or target_srv):
                            self.store.save_history_sources(
                                dest_id, wx_msg=target_loc, wx_server=target_srv, sources=ordered_meta,
                            )
                        if target_loc or target_srv:
                            deliver_step = (target_loc, target_srv)
                    err_report = (
                        f"转发到微信仅部分完成（{_forward_err_text(code)}），请在手机微信确认。"
                        if partial
                        else f"转发结果未确认（{_forward_err_text(code)}），请在手机微信确认，勿重复转发。"
                    )

            if deliver_step is not None:
                await self._deliver_replaced_history_card(
                    chat_id,
                    dest_id,
                    src_thread,
                    entries,
                    mode=mode,
                    ordered_meta=ordered_meta,
                    loc=deliver_step[0],
                    srv=deliver_step[1],
                    delete_items=tg_items if settled_ok else None,
                    combine_title=combine_title or "",
                )
            elif settled_ok and should_replace_tg:
                await self._delete_tg_msgs(chat_id, tg_items)
        finally:
            if guarded_loc:
                self._delivering_wx_msgs.discard(guarded_loc)
            self.pending_sends[dest_id] -= 1

        if fallback_all:
            await self._fallback_send_native_items(chat_id, dest_id, tg_items)
            return

        if settled_ok:
            if self.cfg.bridge.mark_read_on_reply:
                self._spawn_mark_read(dest_id)
            return

        if err_report:
            reply_id = await self._bot_reply_id(chat_id, first_tg_id)
            await self._report(chat_id, reply_id, err_report, topic=self._topic_for(chat_id, dest_id))
