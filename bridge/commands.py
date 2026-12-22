"""Telegram bot private commands, forum/group commands, and interactive link/find/open pickers."""
from __future__ import annotations

import logging
import re
import secrets
import time

from telethon import Button, errors, functions, types, utils

from . import tghtml
from .formatting import (
    HELP,
    MEDIA_REASONS,
    TG_TEXT_LIMIT,
    TOPIC_GROUP_HELP,
    TOPIC_HELP,
    _chunks,
    _dead_chat,
    _esc,
    _fingerprint,
    _is_official_account,
    _member_label,
    _member_name,
    _msg_topic,
    _reply_target,
    _short,
    _topic_gone,
    format_help,
    format_start,
)
from .groups import GROUP_COMMANDS
from .regions import format_region_zh
from .wechat import APP, APP_GROUP_NOTE, SEND_OK, WeChatError, is_group_id, is_group_note_message

log = logging.getLogger("bridge")

_CMD_RE = re.compile(r"^(/\S+)(?:[ \t\r\n]+([\s\S]*))?$")
_PAT_SELF_TOKENS = frozenset({"me", "self", "我", "自己"})
_PAT_SYSTEM_THREADS = frozenset({"filehelper", "weixin", "fmessage", "medianote", "newsapp", "floatbottle"})
_PAT_PICK_LIMIT = 10
_JIELONG_WAIT_TTL = 300.0


def _split_command(text: str) -> tuple[str, str]:
    """Split `/cmd[@bot] [arg]` on any whitespace (including newlines), returning `(cmd, arg)`."""
    m = _CMD_RE.match((text or "").strip())
    if not m:
        return "", ""
    return m.group(1), m.group(2) or ""


def _callback_msg_id(event) -> int | None:
    mid = (
        getattr(event, "message_id", None)
        or getattr(event, "msg_id", None)
        or getattr(getattr(event, "original_update", None), "msg_id", None)
    )
    return mid if isinstance(mid, int) else None


def _parse_jielong_start(raw: str) -> tuple[str, str, str | None, str | None] | None:
    """Parse `/jielong` start arguments (multiline or `|` / `｜` separated).

    Returns `(title, entry_text, fmt, extra)` or `None` when fewer than 2 non-empty fields are provided.
    """
    normalized = (raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return None
    lines = [ln.strip() for ln in normalized.split("\n") if ln.strip()]
    if len(lines) >= 2:
        title = lines[0]
        entry = lines[1]
        fmt = lines[2] if len(lines) >= 3 else None
        extra = "\n".join(lines[3:]) if len(lines) >= 4 else None
        return title, entry, fmt, extra
    parts = [p.strip() for p in re.split(r"[|｜]", lines[0], maxsplit=3)]
    if len(parts) >= 2 and parts[0] and parts[1]:
        fmt = parts[2] if len(parts) >= 3 and parts[2] else None
        extra = parts[3] if len(parts) >= 4 and parts[3] else None
        return parts[0], parts[1], fmt, extra
    return None


class CommandsMixin:
    """Mixin on Bridge handling private bot commands, forum setup, /link pickers, and /members."""

    async def on_forum_message(self, event) -> None:
        """Group messages received by the bot from owner (topics mode: forums and standalone groups;
        groups mode: dedicated official-accounts forum and /oaforum)."""
        msg = event.message
        if msg.action or msg.via_bot_id:
            return
        text = (msg.message or "").strip()
        cmd, arg = _split_command(text)
        cmd_name, _, at_bot = cmd.partition("@")
        cmd_name = cmd_name.lower() if cmd_name.startswith("/") else ""
        if at_bot and at_bot.lower() != self.bot_me.username.lower():
            cmd_name = ""
        if cmd_name == "/forum" and self.topics:
            await self._set_forum(event)
            return
        if cmd_name == "/oaforum":
            await self._set_oa_forum(event, arg.strip())
            return
        is_forum = self._is_forum_chat(event.chat_id)
        if not is_forum and not self.bot_only:
            return
        if not is_forum and cmd_name == "/start" and arg.strip().startswith("wx_"):
            tok = arg.strip()[3:]
            wx_id = self.store.get(f"sg:{tok}")
            if wx_id:
                try:
                    chat = await event.get_chat() if hasattr(event, "get_chat") else getattr(event, "chat", None)
                except Exception:
                    chat = None
                if getattr(chat, "forum", False):
                    await self._send_group_notice(
                        event.chat_id, msg.id,
                        "⚠️ 这个群开启了「话题」，不能绑定为普通单会话群；请选择未开启话题的普通群。")
                    return
                if hasattr(event, "delete"):
                    try:
                        await event.delete()
                    except Exception:
                        pass
                title, flushed = await self._finish_bot_group_bind(wx_id, event.chat_id)
                extra = f"\n📨 已补发暂存的 {flushed} 条消息。" if flushed else ""
                extra += await self._bot_group_read_warning(event.chat_id)
                if extra.strip():
                    await self._send_group_bot_message(event.chat_id, extra.strip(), silent=True)
                return
        if self._thread_for_event(event) is not None:
            await self.on_tg_message(event)
            return
        if not cmd_name:
            return
        if not is_forum:
            # Unlinked non-forum group in bot-only modes: allow on-demand /link into a standalone group.
            if cmd_name == "/link":
                try:
                    chat = await event.get_chat() if hasattr(event, "get_chat") else getattr(event, "chat", None)
                except Exception:
                    chat = None
                if getattr(chat, "forum", False):
                    if self.topics:
                        await self._send_group_notice(
                            event.chat_id, msg.id,
                            "这个群开启了「话题」，但还不是当前话题群。\n"
                            "• 要把它设为话题群，请先发送 <code>/forum</code>（公众号专用群发 <code>/oaforum</code>）；\n"
                            "• 要把单个微信会话绑定到独立群，请在<b>未开启话题</b>的普通群里发送 <code>/link</code>。")
                    else:
                        await self._send_group_notice(
                            event.chat_id, msg.id,
                            "这个群开启了「话题」：公众号专用群请发 <code>/oaforum</code>；"
                            "绑定单个微信会话请改用<b>未开启话题</b>的普通群。")
                    return
                await self._handle_group_link(event, arg.strip())
            return
        # The General topic, or a topic not bound to a WeChat chat: only a few commands do anything.
        topic = _msg_topic(msg)
        if cmd_name == "/link":
            if topic is None:
                await self._send_group_notice(
                    event.chat_id, msg.id,
                    "请打开要绑定的话题，在话题里发送 <code>/link</code>；"
                    "想为微信会话新建话题，私聊我发 <code>/open</code>。")
            else:
                await self._handle_group_link(event, arg.strip())
        elif cmd_name == "/help":
            await self._reply_and_cleanup_group_notice(
                event.chat_id, msg.id, format_help(TOPIC_GROUP_HELP, web_app=self.web_app is not None),
                topic=topic, delay=self._panel_notice_ttl, label="/help reply",
            )
        elif cmd_name in ("/wx", "/unlink", "/members", "/at", "/recall", "/rename", "/title", "/avatar",
                          "/contact", "/info", "/card", "/sharecard",
                          "/pat", "/jielong",
                          "/call", "/remark", "/labels", "/transfers", *GROUP_COMMANDS) or (
            self.web_app is not None and cmd_name in ("/moments", "/pyq")
        ):
            await self._send_group_notice(event.chat_id, msg.id,
                                          "这个话题还没有绑定微信会话，发送 <code>/link</code> 绑定。")

    async def _set_oa_forum(self, event, arg: str = "") -> None:
        chat_id, msg_id = event.chat_id, event.message.id
        fixed = self.cfg.bridge.official_accounts_forum_chat
        if arg.lower() in ("off", "clear", "disable"):
            if fixed:
                await self._send_group_notice(
                    chat_id, msg_id,
                    f"公众号话题群已由 TG_OA_FORUM_CHAT / official_accounts_forum_chat 固定为 <code>{fixed}</code>。"
                    "要取消，请清空该配置后重启。")
                return
            self.oa_forum_chat = None
            self.store.set("oa_forum_chat", "")
            self._forum_warned_at = None
            log.info("Official-accounts forum group cleared")
            await self._send_group_notice(
                chat_id, msg_id,
                "✅ 已取消公众号/服务号专用话题群设置（原有话题绑定已保留）。")
            return
        try:
            chat = await event.get_chat()
        except Exception:
            chat = None
        if not getattr(chat, "forum", False):
            await self._send_group_notice(
                chat_id, msg_id,
                "这个群还没有开启「话题」：请在群设置中开启话题（Topics），"
                "并把我设为管理员、勾选「管理话题」权限，然后再发 <code>/oaforum</code>。")
            return
        bound = self.store.thread_for_topic_group(chat_id) if self.topics else self.store.thread_for_chat(chat_id)
        if bound is not None:
            await self._send_group_notice(
                chat_id, msg_id,
                "这个群当前已绑定到一个普通微信会话。请新建一个专用的话题群（或先发送 <code>/unlink</code> 解绑），"
                "再发送 <code>/oaforum</code>。")
            return
        if fixed and fixed != chat_id:
            await self._send_group_notice(
                chat_id, msg_id,
                f"公众号话题群已由 TG_OA_FORUM_CHAT / official_accounts_forum_chat 固定为 <code>{fixed}</code>。"
                f"要改用这个群，请改为 <code>{chat_id}</code>（或删掉它）后重启。")
            return
        old = self.oa_forum_chat
        self.oa_forum_chat = chat_id
        self.store.set("oa_forum_chat", str(chat_id))
        self._forum_warned_at = None
        log.info("Official-accounts forum group set to %s (was %s)", chat_id, old)
        text = "✅ 已把当前群设为<b>公众号/服务号专用话题群</b>。每个公众号/服务号会自动在这里生成独立话题。"
        if old and old != chat_id:
            text += f"\n\n（原公众号话题群 <code>{old}</code> 的绑定已保留，改回去即可恢复。）"
        if not self.cfg.bridge.bridge_official_accounts:
            text += ("\n\n⚠️ 当前尚未开启公众号/服务号转发：请在 <code>.env</code> 设置 "
                     "<code>BRIDGE_OFFICIAL_ACCOUNTS=true</code>（或在 <code>config/config.toml</code> 中设 "
                     "<code>bridge_official_accounts = true</code>）后重启生效。")
        await self._send_group_notice(chat_id, msg_id, text)

    async def _set_forum(self, event) -> None:
        chat_id, msg_id = event.chat_id, event.message.id
        try:
            chat = await event.get_chat()
        except Exception:
            chat = None
        if not getattr(chat, "forum", False):
            await self._send_group_notice(
                chat_id, msg_id,
                "这个群还没有开启「话题」：请在群设置中开启话题（Topics），"
                "并把我设为管理员、勾选「管理话题」权限，然后再发 <code>/forum</code>。")
            return
        if self.store.thread_for_topic_group(chat_id) is not None:
            await self._send_group_notice(
                chat_id, msg_id,
                "这个群当前已绑定到一个普通微信会话。请新建一个专用的话题群（或先发送 <code>/unlink</code> 解绑），"
                "再发送 <code>/forum</code>。")
            return
        fixed = self.cfg.bridge.forum_chat
        if fixed and fixed != chat_id:
            await self._send_group_notice(
                chat_id, msg_id,
                f"话题群已由 TG_FORUM_CHAT 固定为 <code>{fixed}</code>。要改用这个群，"
                f"请把 TG_FORUM_CHAT 改为 <code>{chat_id}</code>（或删掉它）后重启。")
            return
        old = self.forum_chat
        self.forum_chat = chat_id
        self.store.set("forum_chat", str(chat_id))
        self._forum_warned_at = None
        log.info("Forum group set to %s (was %s)", chat_id, old)
        text = "✅ 已把当前群设为桥接话题群。新的微信消息会自动在这里创建话题；私聊我发 <code>/open</code> 可主动新建话题。"
        if old and old != chat_id:
            text += f"\n\n（原话题群 <code>{old}</code> 的绑定已保留，改回去即可恢复。）"
        await self._send_group_notice(chat_id, msg_id, text)

    async def _send_members(
        self, chat_id: int, reply_to: int | None, thread_id: str, query: str,
        *, cmd_msg_id: int | None = None,
    ) -> None:
        if not is_group_id(thread_id):
            await self.bot.send_message(chat_id, "只有在微信群聊里才能查看群成员", reply_to=reply_to)
            return
        try:
            members = await self.wx.group_members(thread_id, search=query or None)
        except WeChatError as e:
            await self.bot.send_message(chat_id, f"获取群成员失败：{e.code}", reply_to=reply_to)
            return
        terms = query.lower().split() if query else []
        if not members:
            await self.bot.send_message(chat_id, "没有匹配的群成员" if query else "没有拿到群成员", reply_to=reply_to)
            return
        lines = []
        for m in members:
            label = _member_label(m)
            disp = (self._known_remark(str(m.get("id") or "")) or m.get("displayName") or "").strip()
            nick = (m.get("nickname") or "").strip()
            alias = (m.get("alias") or "").strip()
            extras: list[str] = []
            if disp and disp != label:
                extras.append(disp)
            if nick and nick not in (label, disp):
                extras.append(nick)
            if alias and alias not in (label, disp, nick) and any(t in alias.lower() for t in terms):
                extras.append(f"微信号 {alias}")
            extra = f" （{_esc(' · '.join(extras))}）" if extras else ""
            lines.append(f"• <code>@{_esc(label)}</code>{extra}")
        header = f"<b>群成员</b>（{len(members)} 人，点按可复制）：\n也可直接发送 <code>@所有人</code>\n\n"
        pages: list[str] = []
        cur = header
        cur_u16 = tghtml.utf16_len(cur)
        for line in lines:
            line_u16 = tghtml.utf16_len(line)
            if cur and cur_u16 + line_u16 + 1 > TG_TEXT_LIMIT:
                pages.append(cur.rstrip())
                cur = ""
                cur_u16 = 0
            if line_u16 > TG_TEXT_LIMIT:
                parts = tghtml.split_html(line, TG_TEXT_LIMIT)
                for p in parts[:-1]:
                    if p.rstrip():
                        pages.append(p.rstrip())
                cur = parts[-1] + "\n"
                cur_u16 = tghtml.utf16_len(cur)
            else:
                cur += line + "\n"
                cur_u16 += line_u16 + 1
        if cur:
            pages.append(cur.rstrip())
        deleted = await self._delete_cmd_msg(chat_id, cmd_msg_id)
        top = self._topic_for(chat_id, thread_id)
        first_reply = top if deleted else (reply_to if reply_to is not None else top)
        if top is not None and first_reply is not None and first_reply != top:
            remember = getattr(self.bot, "_remember_msg_thread", None)
            if callable(remember):
                remember(chat_id, first_reply, top)
        for i, part in enumerate(pages):
            target = first_reply if i == 0 else top
            kw: dict = {"parse_mode": "html", "silent": True}
            if target is not None:
                kw["reply_to"] = target
            sent = await self.bot.send_message(chat_id, part, **kw)
            if sent is not None and getattr(sent, "id", None) is not None:
                self._schedule_delete_notice(chat_id, sent.id, self._panel_notice_ttl, label="/members reply")

    def _make_ui_token(self, payload: dict) -> bytes:
        if len(self._ui_tokens) >= 400:
            for k in list(self._ui_tokens)[:200]:
                self._ui_tokens.pop(k, None)
        token = secrets.token_hex(6)
        self._ui_tokens[token] = payload
        return f"ui:{token}".encode()

    async def _wx_search_candidates(self, query: str, limit: int = 10) -> list[dict]:
        q = query.strip()
        items: list[dict] = []
        seen: set[str] = set()

        def add(raw: dict, default_kind: str | None = None) -> None:
            tid = str(raw.get("id") or "").strip()
            if not tid or tid in seen or tid == "@placeholder_foldgroup":
                return
            seen.add(tid)
            kind = raw.get("kind") or default_kind or ("group" if is_group_id(tid) else "direct")
            name = (raw.get("displayName") or raw.get("remark") or raw.get("nickname") or tid).strip()
            items.append({
                "id": tid, "name": name, "kind": kind, "relation": raw.get("relation"),
                "classification": raw.get("classification"),
            })

        if not q:
            try:
                for t in await self.wx.list_threads(limit=limit):
                    add(t)
            except WeChatError as e:
                log.debug("list_threads failed: %s", e.code)
            return items[:limit]

        if " " not in q:
            try:
                add(await self.wx.thread(q))
            except WeChatError:
                pass
        try:
            # Show friends first, followed by people you share a group with (or who removed you).
            found = await self.wx.search_contacts(q, limit=limit, relation="all")
            for c in sorted(found, key=lambda c: c.get("relation") not in (None, "friend")):
                add(c, "direct")
        except WeChatError as e:
            log.debug("search_contacts failed: %s", e.code)
        try:
            for g in await self.wx.search_groups(q, limit=limit):
                add(g, "group")
        except WeChatError as e:
            log.debug("search_groups failed: %s", e.code)
        if len(items) < limit:
            ql = q.lower()
            try:
                for t in await self.wx.list_threads(limit=30):
                    name = str(t.get("displayName") or "")
                    tid = str(t.get("id") or "")
                    if ql in name.lower() or ql in tid.lower():
                        add(t)
            except WeChatError:
                pass
        return items[:limit]

    async def _list_tg_groups(self, limit: int = 12) -> list[tuple[int, str, str | None]]:
        iter_dialogs = getattr(self.user, "iter_dialogs", None)
        if not callable(iter_dialogs):
            return []
        unlinked: list[tuple[int, str, str | None]] = []
        linked: list[tuple[int, str, str | None]] = []
        try:
            async for d in iter_dialogs(limit=80):
                if not getattr(d, "is_group", False):
                    continue
                cid = d.id
                if self._is_forum_chat(cid):
                    continue
                title = (getattr(d, "title", None) or getattr(d, "name", None) or str(cid)).strip()
                wx_id = self.store.thread_for_chat(cid)
                entry = (cid, title, wx_id)
                (linked if wx_id else unlinked).append(entry)
        except Exception as e:
            log.info("Could not list Telegram dialogs: %s", e)
            return []
        return (unlinked + linked)[:limit]

    def _wx_picker_buttons(self, cands: list[dict], *, action: str, extra: dict | None = None,
                           current: tuple[int, int | None] | None = None,
                           cancel_extra: dict | None = None) -> list[list]:
        rows: list[list] = []
        for c in cands[:8]:
            icon = "👥" if c["kind"] == "group" else ("📰" if _is_official_account(c) else "👤")
            linked = self._dest_for_thread(c["id"])
            if current is not None and linked == current:
                suffix = "（当前）"
            elif linked is not None:
                suffix = "（已绑）"
            else:
                suffix = ""
            payload = {"action": action, "wx_id": c["id"], "wx_name": c["name"], "kind": c["kind"], **(extra or {})}
            rows.append([Button.inline(f"{icon} {c['name'][:22]}{suffix}", self._make_ui_token(payload))])
        cancel_payload = {"action": "cancel", **(cancel_extra or {})}
        rows.append([Button.inline("❌ 取消", self._make_ui_token(cancel_payload))])
        return rows

    def _tg_picker_buttons(self, groups: list[tuple[int, str, str | None]], *, action: str,
                           extra: dict | None = None) -> list[list]:
        rows: list[list] = []
        for cid, title, wx_id in groups[:10]:
            prefix = "🔗" if wx_id else "💬"
            suffix = "（已绑）" if wx_id else ""
            payload = {"action": action, "tg_chat": cid, "tg_title": title, **(extra or {})}
            rows.append([Button.inline(f"{prefix} {title[:22]}{suffix}", self._make_ui_token(payload))])
        rows.append([Button.inline("❌ 取消", self._make_ui_token({"action": "cancel"}))])
        return rows

    async def _send_group_bot_message(self, chat_id: int, text: str, *, reply_to: int | None = None,
                                      buttons=None, silent: bool = False):
        try:
            return await self.bot.send_message(
                chat_id, text, parse_mode="html", reply_to=reply_to, buttons=buttons, silent=silent)
        except Exception as e:
            if not _dead_chat(e):
                raise
            if self.bot_only or self._is_forum_chat(chat_id):  # bot-only or forum: do not invite via user
                log.info("Bot cannot send to group %s: %s", chat_id, e)
                return None
        try:
            if chat_id < -1000000000000:
                res = await self.user(functions.channels.InviteToChannelRequest(
                    channel=await self.user.get_input_entity(chat_id), users=[self.bot_input]))
            else:
                res = await self.user(functions.messages.AddChatUserRequest(
                    chat_id=utils.resolve_id(chat_id)[0], user_id=self.bot_input, fwd_limit=0))
            await self._delete_edit_service_msgs(
                self.user, chat_id, getattr(res, "updates", res),
                (types.MessageActionChatAddUser,), label="chat invite",
            )
        except Exception as inv_err:
            log.info("Could not invite bot to group %s: %s", chat_id, inv_err)
            return None
        try:
            return await self.bot.send_message(
                chat_id, text, parse_mode="html", reply_to=None, buttons=buttons, silent=silent)
        except Exception as e2:
            log.info("Bot still could not send to group %s after invite: %s", chat_id, e2)
            return None

    async def _send_group_notice(self, chat_id: int, reply_to: int | None, text: str, buttons=None) -> None:
        sent = await self._send_group_bot_message(chat_id, text, reply_to=reply_to, buttons=buttons)
        if sent is None and not self.bot_only and not self._is_forum_chat(chat_id) and hasattr(self.user, "send_message"):
            try:
                await self.user.send_message(
                    chat_id, f"⚠️ 请先把 @{self.bot_me.username} 拉进这个群，再发送 /link", reply_to=reply_to)
            except Exception as e:
                log.info("Fallback user notice in %s failed: %s", chat_id, e)

    async def _reply_and_cleanup_group_notice(
        self,
        chat_id: int,
        cmd_msg_id: int | None,
        text: str,
        *,
        topic: int | None = None,
        delay: float | None = None,
        label: str,
    ) -> None:
        """Delete the command, send a silent group notice (auto-inviting bot if needed), and auto-delete it."""
        deleted = await self._delete_cmd_msg(chat_id, cmd_msg_id)
        reply_to = None if deleted else await self._bot_reply_id(chat_id, cmd_msg_id)
        if topic is not None and reply_to is not None and reply_to != topic:
            remember = getattr(self.bot, "_remember_msg_thread", None)
            if callable(remember):
                remember(chat_id, reply_to, topic)
        target = reply_to if reply_to is not None else topic
        sent = await self._send_group_bot_message(chat_id, text, reply_to=target, silent=True)
        if sent is None and not self.bot_only and not self._is_forum_chat(chat_id) and hasattr(self.user, "send_message"):
            try:
                await self.user.send_message(
                    chat_id, f"⚠️ 请先把 @{self.bot_me.username} 拉进这个群，再发送 /link",
                    **({"reply_to": None if deleted else cmd_msg_id} if (not deleted and cmd_msg_id) else {}),
                )
            except Exception as e:
                log.info("Fallback user notice in %s failed: %s", chat_id, e)
            return
        if sent is not None and getattr(sent, "id", None) is not None:
            ttl = self._cmd_notice_ttl if delay is None else delay
            self._schedule_delete_notice(chat_id, sent.id, ttl, label=label)

    async def on_tg_unlinked_command(self, event) -> None:
        msg = event.message
        if not msg or msg.action or msg.via_bot_id or self._is_forum_chat(event.chat_id):
            return
        text = (msg.message or "").strip()
        cmd, _, arg = text.partition(" ")
        cmd_name, _, at_bot = cmd.partition("@")
        if at_bot and at_bot.lower() != self.bot_me.username.lower():
            return
        if cmd_name.lower() == "/link":
            await self._handle_group_link(event, arg.strip())

    async def _bot_group_read_warning(self, chat_id: int) -> str:
        """In bot-only groups, warn if the bot cannot read regular messages (privacy mode on & not admin)."""
        if not self.bot_only or self._is_forum_chat(chat_id):
            return ""
        if getattr(self.bot_me, "bot_chat_history", False):
            return ""
        get_perms = getattr(self.bot, "get_permissions", None)
        if not callable(get_perms):
            return ""
        try:
            perm = await get_perms(chat_id, self.bot_me)
        except Exception:
            return ""
        if getattr(perm, "is_admin", False):
            return ""
        return (f"\n\n⚠️ 请把 @{_esc(self.bot_me.username)} 设为本群<b>管理员</b>"
                "（或在 @BotFather 关闭群隐私模式），否则群里发送的普通消息不会转发到微信。")

    async def _standalone_link_notes(self, chat_id: int, moved_from_topic: bool, *, check_perm: bool = True) -> str:
        notes = ""
        if moved_from_topic:
            notes += "\n（已解除原话题绑定并保留历史；之后在本群发 <code>/unlink</code> 可回到话题群。）"
        if check_perm:
            notes += await self._bot_group_read_warning(chat_id)
        return notes

    async def _handle_group_link(self, event, arg: str) -> None:
        chat_id = event.chat_id
        msg_id = event.message.id
        if not self.wx_ready:
            await self._send_group_notice(chat_id, msg_id, "微信还没有登录，请先在私聊中扫码或发 /wxlogin。")
            return
        chat_obj = getattr(event, "chat", None)
        if chat_obj is None and hasattr(event, "get_chat"):
            try:
                chat_obj = await event.get_chat()
            except Exception:
                chat_obj = None
        tg_title = (getattr(chat_obj, "title", None) or str(chat_id)).strip()
        is_forum = self._is_forum_chat(chat_id)
        topic = _msg_topic(event.message) if is_forum else None
        noun = "话题" if is_forum else "群"
        cands = await self._wx_search_candidates(arg, limit=10)
        if arg and " " not in arg:
            exact = next((c for c in cands if c["id"] == arg), None)
            if exact:
                prev = self._dest_for_thread(exact["id"])
                moved_from_topic = self.topics and not is_forum and prev is not None and prev[1] is not None
                wx_title, _ = await self._complete_link(exact["id"], chat_id, exact["name"], notify_group=False,
                                                        tg_topic=topic)
                notes = await self._standalone_link_notes(chat_id, moved_from_topic) if (self.bot_only and not is_forum) else ""
                text = f"✅ 已将当前{noun}绑定到微信会话：<b>{_esc(wx_title)}</b>\n<code>{_esc(exact['id'])}</code>{notes}"
                if "⚠️" in notes:
                    await self._send_group_notice(chat_id, msg_id, text)
                else:
                    await self._reply_and_cleanup_group_notice(
                        chat_id, msg_id, text, topic=topic, label="/link reply",
                    )
                return
        if not cands:
            hint = (f"没有找到匹配「{_esc(arg)}」的微信联系人或群。" if arg
                    else "暂时没有获取到最近的微信会话，请发 <code>/link 关键词</code> 搜索。")
            await self._send_group_notice(chat_id, msg_id, hint)
            return
        buttons = self._wx_picker_buttons(
            cands, action="link_bind",
            extra={"tg_chat": chat_id, "tg_title": tg_title, "in_group": True, "tg_topic": topic, "cmd_msg": msg_id},
            current=(chat_id, topic),
            cancel_extra={"chat_id": chat_id, "cmd_msg": msg_id, "in_group": True})
        header = f"<b>搜索「{_esc(arg)}」的结果</b>" if arg else f"<b>选择要绑定到此{noun}的微信会话</b>"
        tip = "点下方按钮即可绑定（也可发 <code>/link 关键词</code> 缩小范围）："
        await self._send_group_notice(chat_id, msg_id, f"{header}\n{tip}", buttons=buttons)

    async def _complete_link(self, wx_id: str, tg_chat: int, wx_name: str = "",
                             *, notify_group: bool = False, tg_topic: int | None = None) -> tuple[str, bool]:
        title = wx_name.strip()
        if not title and self.wx_ready:
            try:
                title = (await self.wx.thread(wx_id)).get("displayName") or ""
            except WeChatError:
                if not is_group_id(wx_id):
                    try:
                        title = (await self.wx.contact(wx_id)).get("displayName") or ""
                    except WeChatError:
                        pass
        title = title or wx_id
        if tg_topic and self._is_forum_chat(tg_chat):
            self.store.link_topic(wx_id, tg_chat, tg_topic, title)
        elif self.topics:
            self.store.link_topic_group(wx_id, tg_chat, title)
        else:
            self.store.link(wx_id, tg_chat, title)
        bot_ok = True
        if notify_group:
            sent = await self._send_group_bot_message(
                tg_chat,
                f"🔗 已将此群绑定到微信会话：<b>{_esc(title)}</b>\n<code>{_esc(wx_id)}</code>",
                silent=True)
            bot_ok = sent is not None
        if not self.topics and self.bot_only and not tg_topic and bot_ok:
            if (card_id := self._pending_group_cards.pop(wx_id, None)) and self.owner_id:
                try:
                    await self.bot.edit_message(
                        self.owner_id, card_id,
                        f"✅ 已将 <b>{_esc(title)}</b>（<code>{_esc(wx_id)}</code>）绑定到群组 <code>{tg_chat}</code>。",
                        parse_mode="html", buttons=None)
                except Exception:
                    pass
            if queued := [m for m in self._pending_group_msgs.pop(wx_id, []) if not m.get("recall")]:
                try:
                    th = await self.wx.thread(wx_id) if self.wx_ready else {
                        "id": wx_id, "kind": "group" if is_group_id(wx_id) else "direct", "displayName": title
                    }
                except WeChatError:
                    th = {"id": wx_id, "kind": "group" if is_group_id(wx_id) else "direct", "displayName": title}
                for m in queued:
                    if not self.store.seen_wx_msg(m["id"]):
                        try:
                            await self.forward_to_tg(tg_chat, th, m)
                        except Exception:
                            log.exception("Failed to flush buffered message %s into %s", m.get("id"), tg_chat)
        return title, bot_ok

    async def _edit_ui_msg(self, event, text: str, buttons=None) -> None:
        if hasattr(event, "edit"):
            try:
                await event.edit(text, parse_mode="html", buttons=buttons)
                return
            except errors.MessageNotModifiedError:
                return
            except Exception:
                pass
        chat_id = getattr(event, "chat_id", None) or self.owner_id
        if chat_id is not None:
            await self.bot.send_message(chat_id, text, parse_mode="html", buttons=buttons)

    async def _on_link_search_input(self, event, query: str) -> None:
        wait = self._link_wait
        if not wait or wait.get("mode") != "search_wx":
            return
        if not self.wx_ready:
            self._link_wait = None
            await event.reply("微信还没有登录，请先扫描我发的二维码，或发 /wxlogin。")
            return
        cands = await self._wx_search_candidates(query, limit=10)
        if not cands:
            cancel_btn = [[Button.inline("❌ 取消", self._make_ui_token({"action": "cancel"}))]]
            await event.reply(
                f"没有找到匹配「{_esc(query)}」的微信联系人或群，请换个关键词重试：",
                parse_mode="html", buttons=cancel_btn)
            return
        tg_chat, tg_title = wait["tg_chat"], wait["tg_title"]
        buttons = self._wx_picker_buttons(
            cands, action="link_bind", extra={"tg_chat": tg_chat, "tg_title": tg_title, "in_group": False},
            current=(tg_chat, None))
        await event.reply(
            f"搜索「<b>{_esc(query)}</b>」的结果（将绑定到 <b>{_esc(tg_title)}</b>）：",
            parse_mode="html", buttons=buttons)

    async def _on_ui_callback(self, event, token: str) -> None:
        if event.sender_id != self.owner_id:
            await event.answer("只有桥接账号本人可以操作", alert=True)
            return
        payload = self._ui_tokens.get(token)
        if not payload:
            await event.answer("按钮已过期，请重新发送命令", alert=True)
            return
        action = payload.get("action")
        if str(action).startswith(("fr_", "add_", "ct_")):
            await self.on_contact_ui(event, payload)
            return
        if str(action).startswith("lb_"):
            await self.on_label_ui(event, payload)
            return
        if str(action).startswith("fv_"):
            await self.on_favorite_ui(event, payload)
            return
        if str(action).startswith("gp_"):
            await self.on_group_ui(event, payload)
            return
        if str(action).startswith("tx_"):
            await self.on_transfer_ui(event, payload)
            return
        if str(action).startswith("rp_"):
            await self.on_red_packet_ui(event, payload)
            return
        if action == "cancel":
            self._link_wait = None
            cb_chat = payload.get("chat_id") or getattr(event, "chat_id", None)
            cb_mid = _callback_msg_id(event)
            in_group = bool(payload.get("in_group")) or (isinstance(cb_chat, int) and cb_chat < 0)
            if in_group and isinstance(cb_chat, int):
                if payload.get("cmd_msg") is not None:
                    await self._delete_cmd_msg(cb_chat, payload["cmd_msg"])
                deleted_ui = False
                if cb_mid is not None:
                    try:
                        await self.bot.delete_messages(cb_chat, [cb_mid])
                        deleted_ui = True
                    except Exception as e:
                        log.debug("Could not delete cancelled UI message %s in %s: %s", cb_mid, cb_chat, e)
                if not deleted_ui:
                    await self._edit_ui_msg(event, "已取消操作。")
            else:
                await self._edit_ui_msg(event, "已取消操作。")
            await event.answer("已取消")
            return
        if action == "pat_pick":
            if not self.wx_ready:
                await event.answer("微信尚未登录，请先 /wxlogin", alert=True)
                return
            ok, err = await self._execute_pat(
                payload["chat_id"],
                None,
                payload["thread_id"],
                payload["user_id"],
                target_name=payload.get("name") or "",
                cmd_msg=payload.get("cmd_msg"),
                bot_msg_id=_callback_msg_id(event),
            )
            if ok:
                await event.answer("已拍一拍")
            else:
                await self._edit_ui_msg(event, f"⚠️ 拍一拍失败：{err}")
                await event.answer("发送失败")
            return
        if action == "gn_cancel":
            chat_id = payload["chat_id"]
            wait = self._jielong_wait.pop((chat_id, payload.get("topic_id", 0)), None)
            if wait and wait.get("cmd_msg") is not None:
                await self._delete_cmd_msg(chat_id, wait["cmd_msg"])
            cb_mid = _callback_msg_id(event)
            deleted_ui = False
            if cb_mid is not None:
                try:
                    await self.bot.delete_messages(chat_id, [cb_mid])
                    deleted_ui = True
                except Exception as e:
                    log.debug("Could not delete cancelled jielong prompt %s in %s: %s", cb_mid, chat_id, e)
            if not deleted_ui:
                await self._edit_ui_msg(event, "已取消参与群接龙。")
            await event.answer("已取消")
            return
        if action == "gn_join":
            if not self.wx_ready:
                await event.answer("微信尚未登录，请先 /wxlogin", alert=True)
                return
            await self._start_jielong_join_prompt(
                payload["chat_id"],
                payload["thread_id"],
                payload["join_message_id"],
                note_title=payload.get("title") or "",
                reply_to=_callback_msg_id(event),
            )
            await event.answer("请直接发送接龙内容")
            return
        if action == "bind_req_chat":
            wx_id = payload["wx_id"]
            wx_name = payload.get("wx_name") or wx_id
            await event.answer("请在底部按钮新建或选择群组")
            await self._prompt_request_chat(event.chat_id, wx_id, wx_name)
            return
        if action == "bind_dismiss":
            wx_id = payload["wx_id"]
            self._pending_group_msgs.pop(wx_id, None)
            self._pending_group_cards.pop(wx_id, None)
            await self._edit_ui_msg(event, "🔕 已忽略本次提醒（需要时可随时用 <code>/open</code> 建立群组）。")
            await event.answer("已忽略")
            return
        if action == "open_wx":
            if not self.wx_ready:
                await event.answer("微信还没有登录，请先 /wxlogin", alert=True)
                return
            wx_id = payload["wx_id"]
            preserve_text = bool(payload.get("preserve_text"))
            existed = self._dest_for_thread(wx_id) is not None
            try:
                thread = await self.wx.thread(wx_id)
            except WeChatError:
                thread = {"id": wx_id, "kind": payload.get("kind", "direct"),
                          "displayName": payload.get("name") or wx_id,
                          "classification": payload.get("classification")}
            noun = self._thread_noun(wx_id, thread)
            if await self.ensure_chat(thread) is None:
                if self._needs_manual_group_bind(thread):
                    title_hint = self._title(await self._named_thread(thread))
                    bind_text = (
                        f"➕ <b>为「{_esc(title_hint)}」绑定 Telegram 群</b>\n<code>{_esc(wx_id)}</code>\n\n"
                        "请点击下方按钮新建或选择一个 Telegram 群（选定后会自动改群名并同步微信头像）："
                    )
                    bind_btns = self._bind_group_buttons(wx_id, title_hint)
                    if preserve_text:
                        target_chat = self.owner_id or event.chat_id
                        await self.bot.send_message(target_chat, bind_text, parse_mode="html", buttons=bind_btns)
                        await event.answer(
                            "请到机器人私聊新建或选择群组" if target_chat != event.chat_id else "请新建或选择群组"
                        )
                        await self._prompt_request_chat(target_chat, wx_id, title_hint, thread)
                    else:
                        await self._edit_ui_msg(event, bind_text, buttons=bind_btns)
                        await event.answer("请新建或选择群组")
                        await self._prompt_request_chat(event.chat_id, wx_id, title_hint, thread)
                    return
                if preserve_text:
                    await event.answer(f"⚠️ 无法建立 Telegram {noun}，请查看机器人私聊提示", alert=True)
                else:
                    await self._edit_ui_msg(event, f"⚠️ 无法建立 Telegram {noun}，请查看我刚发的提示。")
                    await event.answer()
                return
            title = self._link_title(wx_id) or self._title(thread)
            jump = await self._chat_jump_url(wx_id)
            jump_btn = [[Button.url("💬 打开聊天", jump)]] if jump else None
            if preserve_text:
                if jump_btn is not None:
                    await event.answer(
                        f"已建{noun}，再点一次「打开聊天」即可进入" if not existed else "已更新跳转按钮，再点一次即可进入"
                    )
                    await self._edit_card_buttons(event, jump_btn)
                elif not existed:
                    fallback_btn = [await self._open_chat_button(
                        wx_id, title, kind=payload.get("kind", "direct"), preserve_text=True
                    )]
                    await event.answer(f"✅ 已建立 Telegram {noun}：{title}，请在聊天列表打开", alert=True)
                    await self._edit_card_buttons(event, fallback_btn)
                else:
                    await event.answer(
                        f"ℹ️ {title} 已经有对应的 Telegram {noun}了，但暂时无法获取跳转链接，请在聊天列表搜索打开",
                        alert=True,
                    )
                return
            msg = (f"ℹ️ <b>{_esc(title)}</b> 已经有对应的 Telegram {noun}了" if existed
                   else f"✅ 已建立 Telegram {noun}：<b>{_esc(title)}</b>")
            await self._edit_ui_msg(event, msg, buttons=jump_btn)
            await event.answer(f"已有{noun}" if existed else f"已建{noun}")
            return
        if action == "link_pick_tg":
            if not self.wx_ready:
                await event.answer("微信还没有登录，请先 /wxlogin", alert=True)
                return
            tg_chat, tg_title = payload["tg_chat"], payload["tg_title"]
            self._link_wait = {"mode": "search_wx", "tg_chat": tg_chat, "tg_title": tg_title}
            cands = await self._wx_search_candidates("", limit=8)
            buttons = self._wx_picker_buttons(
                cands, action="link_bind", extra={"tg_chat": tg_chat, "tg_title": tg_title, "in_group": False},
                current=(tg_chat, None))
            prompt = (
                f"已选 Telegram 群：<b>{_esc(tg_title)}</b>\n\n"
                + ("请点选下方最近的微信会话，或<b>直接回复微信名称/关键词</b>搜索："
                   if cands else "请<b>直接回复微信名称/关键词</b>搜索要绑定的会话：")
            )
            await self._edit_ui_msg(event, prompt, buttons=buttons)
            await event.answer()
            return
        if action == "link_pick_wx":
            wx_id, wx_name = payload["wx_id"], payload["wx_name"]
            groups = await self._list_tg_groups(limit=12)
            if not groups:
                if self.bot_only and not self.topics:
                    await self._edit_ui_msg(
                        event,
                        f"已选微信会话：<b>{_esc(wx_name)}</b>（<code>{_esc(wx_id)}</code>）\n\n"
                        "请点击下方按钮新建或选择要绑定的 Telegram 群：",
                        buttons=self._bind_group_buttons(wx_id, wx_name),
                    )
                    await event.answer("请新建或选择群组")
                    await self._prompt_request_chat(event.chat_id, wx_id, wx_name)
                    return
                await self._edit_ui_msg(
                    event,
                    f"已选微信会话：<b>{_esc(wx_name)}</b>\n\n"
                    f"未检测到可选择的 Telegram 群。请直接到目标 Telegram 群里发送 <code>/link {_esc(wx_id)}</code>。")
                await event.answer()
                return
            buttons = self._tg_picker_buttons(
                groups, action="link_bind", extra={"wx_id": wx_id, "wx_name": wx_name, "in_group": False})
            await self._edit_ui_msg(
                event, f"已选微信会话：<b>{_esc(wx_name)}</b>\n\n请点选要绑定的 Telegram 群：", buttons=buttons)
            await event.answer()
            return
        if action == "link_bind":
            self._link_wait = None
            wx_id = payload["wx_id"]
            wx_name = payload.get("wx_name") or ""
            tg_chat = payload["tg_chat"]
            tg_title = payload.get("tg_title") or str(tg_chat)
            in_group = bool(payload.get("in_group"))
            tg_topic = payload.get("tg_topic")
            if tg_topic is None and self._is_forum_chat(tg_chat):
                await self._edit_ui_msg(event, "⚠️ 这是当前话题群，请在其中的某个话题里发送 <code>/link</code>。")
                await event.answer()
                return
            prev = self._dest_for_thread(wx_id)
            moved_from_topic = self.topics and not tg_topic and prev is not None and prev[1] is not None
            wx_title, bot_ok = await self._complete_link(wx_id, tg_chat, wx_name, notify_group=not in_group,
                                                         tg_topic=tg_topic)
            notes = await self._standalone_link_notes(
                tg_chat, moved_from_topic, check_perm=bot_ok) if (self.bot_only and not tg_topic) else ""
            if in_group:
                if payload.get("cmd_msg") is not None:
                    await self._delete_cmd_msg(tg_chat, payload["cmd_msg"])
                text = (f"✅ 已将当前{'话题' if tg_topic else '群'}绑定到微信会话：<b>{_esc(wx_title)}</b>\n"
                        f"<code>{_esc(wx_id)}</code>{notes}")
            else:
                text = f"✅ 已绑定：<b>{_esc(tg_title)}</b> ↔ <b>{_esc(wx_title)}</b>\n<code>{_esc(wx_id)}</code>{notes}"
                if not bot_ok:
                    text += f"\n\n⚠️ 机器人暂未进入该群，请把 @{_esc(self.bot_me.username)} 拉进「{_esc(tg_title)}」后再使用。"
            await self._edit_ui_msg(event, text)
            await event.answer("绑定成功")
            if in_group and "⚠️" not in notes:
                cb_mid = _callback_msg_id(event)
                if cb_mid is not None:
                    self._schedule_delete_notice(tg_chat, cb_mid, self._cmd_notice_ttl, label="/link reply")
            return
        await event.answer()

    # ======================================================================
    # bot commands (private chat with the bot, from you only)
    # ======================================================================
    async def on_bot_command(self, event) -> None:
        cmd, _, arg = event.raw_text.partition(" ")
        cmd, arg = cmd.split("@")[0].lower(), arg.strip()
        noun = "话题" if self.topics else "群"
        try:
            if cmd == "/start":
                start_body = format_start(
                    topics=self.topics,
                    bot_only=self.bot_only,
                    web_app=self.web_app is not None,
                    wx_state=self._wx_state_text(),
                    wx_account=self.wx.account or "",
                    linked_count=len(self._link_rows()),
                    forum_ready=bool(self.forum_chat) if self.topics else True,
                )
                await event.reply(start_body, parse_mode="html", buttons=self._private_keyboard())
            elif cmd == "/help":
                help_body = format_help(TOPIC_HELP if self.topics else HELP, web_app=self.web_app is not None)
                await event.reply(help_body, parse_mode="html", buttons=self._private_keyboard())
            elif cmd in ("/card", "/sharecard"):
                await event.reply(
                    f"🪪 请在要发送名片的微信会话（对应 Telegram {noun}）内发送 <code>/card [关键词 | me]</code>。",
                    parse_mode="html",
                    buttons=self._private_keyboard(),
                )
            elif cmd == "/pat":
                await event.reply(
                    f"👋 请在要拍一拍的微信会话（对应 Telegram {noun}）内发送 <code>/pat</code>"
                    "（群聊可回复对方消息或加成员关键词）。",
                    parse_mode="html",
                    buttons=self._private_keyboard(),
                )
            elif cmd == "/jielong":
                await event.reply(
                    f"📋 请在微信群对应的 Telegram {noun}内发送 <code>/jielong 标题 | 第一条</code> 发起群接龙，"
                    "或回复接龙消息发 <code>/jielong 内容</code> / 点消息下方的「➕ 参与接龙」按钮参与。",
                    parse_mode="html",
                    buttons=self._private_keyboard(),
                )
            elif cmd == "/status":
                up = int(time.time() - self.started)
                state = self._wx_state_text()
                mode = ""
                if self.topics:
                    forum = f"<code>{self.forum_chat}</code>" if self.forum_chat else "未设置（在群里发 /forum）"
                    proto = "" if self.cfg.telegram.has_mtproto else " · Bot API"
                    mode = f"\n模式：话题群 {forum}{proto}"
                    standalone = sum(1 for _, c, _, _ in self.store.list_topic_groups() if not self._is_forum_chat(c))
                    if standalone:
                        mode += f"（另含 {standalone} 个独立群）"
                elif self.bot_only:
                    proto = "MTProto" if self.cfg.telegram.has_mtproto else "Bot API"
                    mode = f"\n模式：群组（仅机器人 · {proto}）"
                    if self._pending_group_msgs:
                        mode += f"（{len(self._pending_group_msgs)} 个会话待绑群）"
                if self.oa_forum_chat:
                    oa_note = "" if self.cfg.bridge.bridge_official_accounts else "（未开启 bridge_official_accounts）"
                    mode += f"\n公众号话题群：<code>{self.oa_forum_chat}</code>{oa_note}"
                if getattr(self, "_voip_authorized", False) and getattr(self, "voip_me", None) is not None:
                    vname = _esc(utils.get_display_name(self.voip_me) or str(getattr(self.voip_me, "id", "")))
                    vstate = "已就绪" if self.voip_ready else ("已暂停" if not self.voip_enabled else "待激活")
                    mode += f"\n原生 VoIP：{vstate}（{vname}）"
                mode += self._wx_auto_relogin_status_line()
                if self.wx_ready:
                    try:
                        page = await self.wx.contact_requests(direction="incoming", actionable=True, limit=1)
                        if pending := int(page.get("pendingIncomingCount") or 0):
                            mode += f"\n好友请求：{pending} 条待处理（发 /requests 查看）"
                    except (WeChatError, ValueError, TypeError):
                        pass  # not readable right now
                    try:
                        pending_tx = await self.wx.pending_transfers(direction="received")
                        if pending_tx:
                            mode += f"\n待收转账：{len(pending_tx)} 笔待处理（发 /transfers 查看）"
                    except (WeChatError, ValueError, TypeError):
                        pass  # not readable right now
                await event.reply(f"运行 {up // 3600}h{up % 3600 // 60}m，已转发 {self.forwarded} 条，"
                                  f"已连接 {len(self._link_rows())} 个会话。\n"
                                  f"微信：{state}，账号 <code>{_esc(self.wx.account or '-')}</code>{mode}",
                                  parse_mode="html", buttons=self._private_keyboard())
            elif cmd in ("/chats", "/list"):
                rows = self._link_rows()
                kw = arg.lower()
                if kw:
                    rows = [r for r in rows if kw in r[0].lower() or kw in r[1].lower() or kw in r[2]]
                if not rows:
                    return await event.reply(
                        "没有找到匹配的已连接会话" if kw else "还没有任何已连接的会话",
                        buttons=self._private_keyboard(),
                    )
                lines = [
                    f"• {_esc(title or wx_id)} — <code>{_esc(wx_id)}</code> ↔ <code>{_esc(where)}</code>"
                    for wx_id, title, where in rows[:40]
                ]
                suffix = f"\n\n共 {len(rows)} 个会话（仅显示前 40 个）" if len(rows) > 40 else f"\n\n共 {len(rows)} 个会话"
                await event.reply("\n".join(lines) + suffix, parse_mode="html", buttons=self._private_keyboard())
            elif cmd == "/link" and self.topics:
                parts = arg.split()
                if len(parts) == 2:
                    try:
                        tg_chat = int(parts[1])
                    except ValueError:
                        tg_chat = None
                    if tg_chat is not None:
                        wx_id = parts[0]
                        if tg_chat >= 0:
                            return await event.reply(
                                "TG 群 ID 应为负数（普通群如 <code>-123456</code>，超级群如 <code>-1001234567890</code>）。",
                                parse_mode="html")
                        if self._is_forum_chat(tg_chat):
                            return await event.reply(
                                f"<code>{tg_chat}</code> 是当前话题群，不能直接绑定整个群；"
                                f"请打开其中的某个话题，在话题里发送 <code>/link {_esc(wx_id)}</code>。",
                                parse_mode="html")
                        get_entity = getattr(self.bot, "get_entity", None)
                        if callable(get_entity):
                            try:
                                ent = await get_entity(tg_chat)
                            except Exception:
                                ent = None
                            if getattr(ent, "forum", False):
                                return await event.reply(
                                    f"<code>{tg_chat}</code> 开启了「话题」，不能绑定为独立普通群；"
                                    "请改用未开启话题的普通群，或先在该群发送 <code>/forum</code>。",
                                    parse_mode="html")
                        prev = self._dest_for_thread(wx_id)
                        moved_from_topic = prev is not None and prev[1] is not None
                        wx_title, bot_ok = await self._complete_link(wx_id, tg_chat, notify_group=True)
                        notes = await self._standalone_link_notes(tg_chat, moved_from_topic, check_perm=bot_ok)
                        text = f"✅ 已绑定：<b>{_esc(wx_title)}</b> (<code>{_esc(wx_id)}</code> ↔ <code>{tg_chat}</code>){notes}"
                        if not bot_ok:
                            text += (f"\n\n⚠️ 机器人暂时无法在该群发消息，请先把 @{_esc(self.bot_me.username)} "
                                     "拉进群并设为管理员。")
                        await event.reply(text, parse_mode="html")
                        return
                await event.reply(
                    "<b>话题模式下的绑定方式</b>\n\n"
                    f"• <b>绑定到独立新群</b>：新建一个<b>未开启话题</b>的 Telegram 群，把 @{_esc(self.bot_me.username)} "
                    "拉进群并设为管理员，在群里发送 <code>/link</code> [关键词]（也可在这里直接发 <code>/link 微信ID TG群ID</code>）。\n"
                    "• <b>绑定到话题群的话题</b>：打开要绑定的话题，在话题里发送 <code>/link</code> [关键词]。\n"
                    "• <b>新建话题</b>：直接发 <code>/open</code> [关键词]。",
                    parse_mode="html")
            elif cmd == "/link":
                parts = arg.split()
                if len(parts) == 2:
                    try:
                        tg_chat = int(parts[1])
                    except ValueError:
                        tg_chat = None
                    if tg_chat is not None:
                        wx_id = parts[0]
                        if self.bot_only and tg_chat >= 0:
                            return await event.reply(
                                "TG 群 ID 应为负数（普通群如 <code>-123456</code>，超级群如 <code>-1001234567890</code>）。",
                                parse_mode="html")
                        if self._is_forum_chat(tg_chat):
                            return await event.reply(
                                f"<code>{tg_chat}</code> 是当前公众号话题群，不能直接绑定整个群。",
                                parse_mode="html")
                        wx_title, bot_ok = await self._complete_link(
                            wx_id, tg_chat, notify_group=self.bot_only
                        )
                        notes = await self._bot_group_read_warning(tg_chat) if (self.bot_only and bot_ok) else ""
                        if self.bot_only and not bot_ok:
                            notes += (f"\n\n⚠️ 机器人暂时无法在该群发消息，请先把 @{_esc(self.bot_me.username)} "
                                      "拉进群并设为管理员。")
                        await event.reply(
                            f"已绑定：<b>{_esc(wx_title)}</b> (<code>{_esc(wx_id)}</code> ↔ <code>{tg_chat}</code>){notes}",
                            parse_mode="html")
                        return
                if not self.wx_ready:
                    return await event.reply(
                        "🔐 微信尚未登录，请先在手机微信上确认登录或扫码登录，也可以点击下方按钮重新发起登录。",
                        buttons=self._wx_login_buttons())
                if arg:
                    cands = await self._wx_search_candidates(arg, limit=10)
                    if not cands:
                        return await event.reply(
                            f"没有找到匹配「{_esc(arg)}」的微信联系人或群。\n"
                            "💡 也可以直接发送 <code>/link</code> 选择 Telegram 群，或到目标群里直接发送 <code>/link</code>。",
                            parse_mode="html")
                    buttons = self._wx_picker_buttons(cands, action="link_pick_wx")
                    return await event.reply(
                        f"<b>搜索「{_esc(arg)}」的结果</b>\n请先点选要绑定的微信会话：",
                        parse_mode="html", buttons=buttons)
                groups = await self._list_tg_groups(limit=12)
                if not groups:
                    if self.bot_only:
                        cands = await self._wx_search_candidates("", limit=8)
                        buttons = self._wx_picker_buttons(cands, action="link_pick_wx") if cands else None
                        return await event.reply(
                            "<b>绑定 Telegram 群与微信会话</b>\n\n"
                            "• <b>一键新建/选群绑定</b>：点选下方微信会话（或发 <code>/open 关键词</code>），即可弹出 Telegram 原生选群/建群界面。\n"
                            "• <b>在已有群里绑定</b>：把机器人拉进群并设为管理员，在群里发送 <code>/link</code>。",
                            parse_mode="html", buttons=buttons)
                    return await event.reply(
                        "没有检测到可选择的 Telegram 群。\n\n"
                        "💡 <b>最简单的绑定方式</b>：直接到你要绑定的 Telegram 群里发送 <code>/link</code>。\n"
                        "也可以先发送 <code>/link 微信名称</code> 搜索微信会话。",
                        parse_mode="html")
                buttons = self._tg_picker_buttons(groups, action="link_pick_tg")
                await event.reply(
                    "<b>绑定 Telegram 群与微信会话</b>\n\n"
                    "💡 <b>最省事的方式</b>：直接在目标 Telegram 群里发 <code>/link</code>（无需查 ID）。\n\n"
                    "也可以点选下方 Telegram 群（未绑定的群排在前面）：",
                    parse_mode="html", buttons=buttons)
            elif cmd == "/wxlogin":
                await self.request_wechat_login(force_qr=(arg.lower() in ("qr", "scan")))
            elif cmd in ("/voip", "/voiplogin"):
                await self.cmd_voip(event, arg)
            elif cmd in ("/find", "/open", "/requests", "/transfers", "/labels", "/fav", "/favorites", "/add", "/newgroup", "/syncnames", "/me") and not self.wx_ready:
                await event.reply(
                    "🔐 微信尚未登录，请先在手机微信上确认登录或扫码登录，也可以点击下方按钮重新发起登录。",
                    buttons=self._wx_login_buttons())
            elif cmd == "/requests":
                await self.cmd_requests(event)
            elif cmd == "/transfers":
                await self.cmd_transfers(event, arg)
            elif cmd == "/labels":
                await self.cmd_labels(event, arg)
            elif cmd in ("/fav", "/favorites"):
                await self.cmd_favorites(event, arg)
            elif cmd in ("/moments", "/pyq"):
                await self.cmd_moments(event, arg)
            elif cmd in ("/contacts", "/txl"):
                await self.cmd_contacts(event, arg)
            elif cmd in ("/me", "/myqr"):
                await self.cmd_me(event, "qr" if cmd == "/myqr" else arg)
            elif cmd == "/add":
                await self.cmd_add(event, arg)
            elif cmd == "/newgroup":
                await self.cmd_new_group(event, arg)
            elif cmd == "/syncnames":
                await self.cmd_sync_names(event)
            elif cmd == "/find":
                cands = await self._wx_search_candidates(arg, limit=15 if arg else 10)
                if not cands:
                    return await event.reply("没有找到匹配的微信联系人或群" if arg else "暂时没有获取到最近的微信会话")
                lines = []
                for c in cands:
                    icon = "👥" if c["kind"] == "group" else ("📰" if _is_official_account(c) else "👤")
                    item_noun = self._thread_noun(c["id"], c)
                    has_chat = self._dest_for_thread(c["id"]) is not None
                    tag = (f"（已绑{item_noun}）" if (has_chat and self.topics and item_noun == "群")
                           else f"（已建{item_noun}）" if has_chat else "")
                    if c.get("relation") == "non_contact":
                        tag += "（非好友）"
                    lines.append(f"{icon} <b>{_esc(c['name'])}</b>{tag} — <code>{_esc(c['id'])}</code>")
                buttons = []
                for c in cands[:8]:
                    item_noun = self._thread_noun(c["id"], c)
                    has_chat = self._dest_for_thread(c["id"]) is not None
                    lbl = f"{'💬 打开' if has_chat else f'➕ 建{item_noun}'}：{c['name'][:22]}"
                    if has_chat and (jump := await self._chat_jump_url(c["id"])):
                        buttons.append([Button.url(lbl, jump)])
                    else:
                        tok = self._make_ui_token({
                            "action": "open_wx", "wx_id": c["id"], "name": c["name"], "kind": c["kind"],
                            "classification": c.get("classification"),
                        })
                        buttons.append([Button.inline(lbl, tok)])
                header = (f"<b>搜索「{_esc(arg)}」的结果</b>（点按钮可直接建{noun}）：\n\n" if arg
                          else f"<b>最近的微信会话</b>（点按钮可直接建{noun}）：\n\n")
                await event.reply(header + "\n".join(lines), parse_mode="html", buttons=buttons)
            elif cmd == "/open":
                async def _open_picker_rows(items: list[dict]) -> list[list]:
                    rows = []
                    for c in items[:8]:
                        has_chat = self._dest_for_thread(c["id"]) is not None
                        lbl = f"{'💬' if has_chat else '➕'} {c['name'][:24]}"
                        if has_chat and (jump := await self._chat_jump_url(c["id"])):
                            rows.append([Button.url(lbl, jump)])
                        else:
                            rows.append([Button.inline(lbl, self._make_ui_token({
                                "action": "open_wx", "wx_id": c["id"], "name": c["name"], "kind": c["kind"],
                                "classification": c.get("classification"),
                            }))])
                    rows.append([Button.inline("❌ 取消", self._make_ui_token({"action": "cancel"}))])
                    return rows

                if not arg:
                    cands = await self._wx_search_candidates("", limit=10)
                    if not cands:
                        return await event.reply("暂时没有获取到最近的微信会话，请直接发 <code>/open 微信名称</code> 搜索。",
                                                 parse_mode="html")
                    buttons = await _open_picker_rows(cands)
                    return await event.reply("请点选要发起聊天的微信会话（也可直接发 <code>/open 关键词</code>）：",
                                             parse_mode="html", buttons=buttons)
                thread = None
                if " " not in arg:
                    try:
                        thread = await self.wx.thread(arg)
                    except WeChatError:
                        pass
                if thread is None:
                    cands = await self._wx_search_candidates(arg, limit=10)
                    if not cands and " " not in arg and arg.startswith(("wxid_", "gh_")):
                        try:
                            contact = await self.wx.contact(arg)
                            cands = [{"id": arg, "name": contact.get("displayName") or arg, "kind": "direct"}]
                        except WeChatError:
                            pass
                    if not cands:
                        return await event.reply(f"没有找到与「{_esc(arg)}」匹配的微信联系人或群")
                    exact = next((c for c in cands if c["id"] == arg), None)
                    if exact or len(cands) == 1:
                        chosen = exact or cands[0]
                        try:
                            thread = await self.wx.thread(chosen["id"])
                        except WeChatError:
                            thread = {
                                "id": chosen["id"], "kind": chosen["kind"], "displayName": chosen["name"],
                                "classification": chosen.get("classification"),
                            }
                    else:
                        buttons = await _open_picker_rows(cands)
                        return await event.reply(
                            f"找到多个匹配「<b>{_esc(arg)}</b>」的会话，请点选：",
                            parse_mode="html", buttons=buttons)
                target_noun = self._thread_noun(thread["id"], thread)
                existed = self._dest_for_thread(thread["id"]) is not None
                if await self.ensure_chat(thread) is None:
                    if self._needs_manual_group_bind(thread):
                        title_hint = self._title(await self._named_thread(thread))
                        await event.reply(
                            f"➕ <b>为「{_esc(title_hint)}」绑定 Telegram 群</b>\n<code>{_esc(thread['id'])}</code>\n\n"
                            "请点击下方按钮新建或选择一个 Telegram 群（选定后会自动改群名并同步微信头像）：",
                            parse_mode="html",
                            buttons=self._bind_group_buttons(thread["id"], title_hint),
                        )
                        await self._prompt_request_chat(event.chat_id, thread["id"], title_hint, thread)
                        return
                    return await event.reply(f"⚠️ 无法建立 Telegram {target_noun}，请查看我刚发的提示。")
                title = self._link_title(thread["id"]) or self._title(thread)
                jump = await self._chat_jump_url(thread["id"])
                jump_btn = [[Button.url("💬 打开聊天", jump)]] if jump else None
                await event.reply(
                    f"这个会话已经有{target_noun}了：<b>{_esc(title)}</b>" if existed
                    else f"已建{target_noun}：<b>{_esc(title)}</b>",
                    parse_mode="html",
                    buttons=jump_btn,
                )
        except WeChatError as e:
            await event.reply(f"出错：{e.code}")

    async def cmd_me(self, event, arg: str = "") -> None:
        """Private `/me [qr]` command: open Personal Profile (Me) Mini App, or show profile / QR in chat."""
        if not self.wx_ready:
            await event.reply(
                "🔐 微信尚未登录，请先在手机微信上确认登录或扫码登录，也可以点击下方按钮重新发起登录。",
                buttons=self._wx_login_buttons(),
            )
            return
        raw = (arg or "").strip().lower()
        if raw in ("qr", "qrcode", "二维码", "qr colorful", "qr 彩色", "彩色二维码"):
            style = "colorful" if ("color" in raw or "彩" in raw) else "classic"
            try:
                img_bytes, mime, _qr_url, qr_footer = await self.wx.own_qr_code(style=style)
            except WeChatError as e:
                await event.reply(f"⚠️ 获取个人二维码失败：{e.message or e.code}")
                return
            import io
            ext = ".jpg" if "jpeg" in mime else ".png"
            buf = io.BytesIO(img_bytes)
            buf.name = f"wechat-my-qr{ext}"
            caption = f"📱 <b>我的微信二维码</b>\n{_esc(qr_footer)}" if qr_footer else "📱 <b>我的微信二维码</b>"
            await event.reply(caption, file=buf, parse_mode="html")
            return

        wa = getattr(self, "web_app", None)
        if wa is not None:
            wa._prewarm_own_hero()
            await event.reply(
                "点击下方按钮在 Mini App 中查看和编辑个人资料",
                parse_mode="html",
                buttons=[[Button.url("👤 个人资料（我）", wa.me_link())]],
                link_preview=False,
            )
            return

        try:
            prof = await self.wx.own_profile(refresh=(raw == "refresh"))
        except WeChatError as e:
            await event.reply(f"⚠️ 获取个人资料失败：{e.message or e.code}")
            return
        nick = str(prof.get("nickname") or "").strip() or "未设置"
        wxid = str(prof.get("alias") or prof.get("username") or "").strip()
        gender_map = {"male": "男", "female": "女", "unspecified": "未设置"}
        gender = gender_map.get(str(prof.get("gender") or "unspecified").lower(), "未设置")
        reg = prof.get("region") if isinstance(prof.get("region"), dict) else {}
        reg_str = format_region_zh(reg, sep=" · ", omit_cn=False) or "未设置"
        sig = str(prof.get("signature") or "").strip() or "未设置"
        pat = str(prof.get("patSuffix") or "").strip() or "未设置"
        lines = [
            f"👤 <b>{_esc(nick)}</b>",
            f"微信号：<code>{_esc(wxid)}</code>" if wxid else "",
            f"性别：{_esc(gender)}",
            f"地区：{_esc(reg_str)}",
            f"个性签名：{_esc(sig)}",
            f"拍一拍：{_esc(pat)}",
            "",
            "<i>💡 发送 <code>/me qr</code> 获取个人二维码；配置 <code>WEB_APP_URL</code> 可在 Mini App 中完整编辑资料、头像和封面。</i>",
        ]
        await event.reply("\n".join(line for line in lines if line != ""), parse_mode="html")

    # ======================================================================
    # /pat (拍一拍)
    # ======================================================================
    @staticmethod
    def _format_send_failure(res_or_err: dict | WeChatError) -> str:
        if isinstance(res_or_err, WeChatError):
            reason = MEDIA_REASONS.get(res_or_err.code) or res_or_err.code
            display = f"{reason}（{res_or_err.code}）" if reason != res_or_err.code else res_or_err.code
            return _esc(display)
        state = str(res_or_err.get("state") or "failed")
        err_obj = res_or_err.get("error") if isinstance(res_or_err.get("error"), dict) else {}
        raw_reason = str(res_or_err.get("errorCode") or res_or_err.get("reason") or err_obj.get("code") or state)
        reason = MEDIA_REASONS.get(raw_reason) or raw_reason
        display = f"{reason}（{raw_reason}）" if reason != raw_reason else raw_reason
        hint = "（结果未知，请在手机上确认，不要重复发送）" if state == "needs_review" else ""
        return _esc(display + hint)

    async def _execute_pat(
        self,
        chat_id: int,
        reply_to: int | None,
        thread_id: str,
        user_id: str,
        *,
        target_name: str = "",
        reference_message_id: str | None = None,
        cmd_msg: int | None = None,
        bot_msg_id: int | None = None,
        key: str = "",
    ) -> tuple[bool, str]:
        uid = (user_id or "").strip()
        if not uid or is_group_id(uid):
            return False, "目标用户无效"
        key = key or f"tg-pat-{chat_id}-{cmd_msg if cmd_msg is not None else secrets.token_hex(4)}"
        self.pending_sends[thread_id] += 1
        try:
            try:
                res = await self.wx.send_pat(
                    thread_id, uid, key, reference_message_id=reference_message_id,
                )
            except WeChatError as e:
                return False, self._format_send_failure(e)
            if res.get("state") not in SEND_OK:
                return False, self._format_send_failure(res)

            local_id, server_id = self._extract_card_send_ids(res)
            if server_id:
                self.store.add_sent(thread_id, server_id)

            wx_msg = await self._lookup_wx_message(thread_id, local_id, server_id) if (local_id or server_id) else None
            if wx_msg is not None:
                local_id = self.store._norm_id(wx_msg.get("id")) or local_id
                server_id = self.store._norm_id(wx_msg.get("serverId")) or server_id
                if server_id:
                    self.store.add_sent(thread_id, server_id)
                await self._warm_summary_names(wx_msg)
                pat_html = self._body(wx_msg)
            else:
                is_self = bool(self._self_wxid and uid == self._self_wxid)
                who = "自己" if is_self else (target_name or self._cached_display_name(thread_id, uid) or uid)
                pat_html = f"<i>我 拍了拍 {_esc(who)}</i>"

            await self._delete_card_temp_msgs(chat_id, cmd_msg, bot_msg_id)
            top = self._topic_for(chat_id, thread_id)
            sent = await self.bot.send_message(
                chat_id, pat_html, parse_mode="html", reply_to=top, silent=True, link_preview=False,
            )
            if sent is not None and (local_id or server_id):
                self.store.map_message(chat_id, "bot", sent.id, thread_id, local_id, server_id)
                if chat_id < -1000000000000:
                    self.store.map_message(chat_id, "user", sent.id, thread_id, local_id, server_id)
                if not self.bot_only:
                    self._pair(chat_id, _fingerprint(sent), bot=(thread_id, local_id, server_id))
            if self.cfg.bridge.mark_read_on_reply:
                try:
                    await self.wx.mark_read(thread_id)
                except Exception:
                    pass
            return True, ""
        finally:
            self.pending_sends[thread_id] -= 1

    def _pat_picker_buttons(
        self,
        members: list[dict],
        *,
        chat_id: int,
        thread_id: str,
        cmd_msg: int | None,
        include_self: bool = False,
    ) -> list[list]:
        rows: list[list] = []
        row: list = []
        for m in members[:_PAT_PICK_LIMIT]:
            uid = str(m.get("id") or "").strip()
            if not uid or is_group_id(uid):
                continue
            disp = self._known_remark(uid) or _member_name(m) or uid
            tok = self._make_ui_token({
                "action": "pat_pick",
                "chat_id": chat_id,
                "thread_id": thread_id,
                "user_id": uid,
                "name": disp,
                "cmd_msg": cmd_msg,
            })
            row.append(Button.inline(f"👋 {_short(disp, 14)}", tok))
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        if include_self and self._self_wxid:
            rows.append([Button.inline(
                "🙋 拍自己",
                self._make_ui_token({
                    "action": "pat_pick",
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "user_id": self._self_wxid,
                    "name": "自己",
                    "cmd_msg": cmd_msg,
                }),
            )])
        rows.append([Button.inline("❌ 取消", self._make_ui_token({
            "action": "cancel", "chat_id": chat_id, "cmd_msg": cmd_msg, "in_group": True,
        }))])
        return rows

    async def cmd_pat(
        self,
        chat_id: int,
        reply_to: int | None,
        msg,
        thread_id: str,
        arg: str,
        *,
        tg_side: str,
    ) -> None:
        async def say(text: str, buttons=None):
            return await self.bot.send_message(
                chat_id, text, parse_mode="html", reply_to=reply_to, buttons=buttons, link_preview=False,
            )

        if not self.wx_ready:
            await say("🔐 微信尚未登录，登录后再发送拍一拍。")
            return
        if _is_official_account(thread_id) or thread_id in _PAT_SYSTEM_THREADS:
            await say("⚠️ 当前会话不支持拍一拍。")
            return

        q = arg.strip()
        q_clean = q.lstrip("@").strip()
        reply_id = _reply_target(msg)

        if q.lower() in _PAT_SELF_TOKENS or q_clean.lower() in _PAT_SELF_TOKENS:
            self_id = await self._resolve_self_wxid()
            if not self_id:
                await say("⚠️ 暂时无法获取你的微信账号 ID，请稍后重试。")
                return
            ok, err = await self._execute_pat(
                chat_id, reply_to, thread_id, self_id, target_name="自己", cmd_msg=msg.id,
            )
            if not ok:
                await say(f"⚠️ 拍一拍失败：{err}")
            return

        if not is_group_id(thread_id):
            target_uid = thread_id
            ref_mid: str | None = None
            if reply_id and not q:
                if entry := self.store.wx_entry_for_tg(chat_id, reply_id, side=tg_side):
                    if entry[0] == thread_id:
                        orig = await self._lookup_wx_message(thread_id, entry[1], entry[2])
                        if orig:
                            ref_mid = self.store._norm_id(orig.get("id"))
                            sid = str(orig.get("senderId") or "").strip()
                            if sid and not is_group_id(sid):
                                target_uid = sid
            peer_name = self._cached_display_name(thread_id, target_uid) or self._link_title(thread_id) or target_uid
            ok, err = await self._execute_pat(
                chat_id, reply_to, thread_id, target_uid,
                target_name=peer_name, reference_message_id=ref_mid, cmd_msg=msg.id,
            )
            if not ok:
                await say(f"⚠️ 拍一拍失败：{err}")
            return

        # Group chat (`@chatroom` or `@im.chatroom`)
        if reply_id and not q_clean:
            entry = self.store.wx_entry_for_tg(chat_id, reply_id, side=tg_side)
            orig = None
            if entry and entry[0] == thread_id:
                orig = await self._lookup_wx_message(thread_id, entry[1], entry[2])
            if orig:
                sid = str(orig.get("senderId") or "").strip()
                if not sid and self._is_user_outgoing(orig):
                    sid = await self._resolve_self_wxid()
                if sid and not is_group_id(sid):
                    ref_mid = self.store._norm_id(orig.get("id"))
                    t_name = "自己" if (self._self_wxid and sid == self._self_wxid) else (await self._sender_name(orig))
                    ok, err = await self._execute_pat(
                        chat_id, reply_to, thread_id, sid,
                        target_name=t_name, reference_message_id=ref_mid, cmd_msg=msg.id,
                    )
                    if not ok:
                        await say(f"⚠️ 拍一拍失败：{err}")
                    return
            await say("⚠️ 找不到被回复消息对应的群成员，请回复群成员的消息或发送 <code>/pat 成员名</code>。")
            return

        try:
            raw_members = await self.wx.group_members(thread_id, search=q_clean or None)
        except WeChatError as e:
            await say(f"⚠️ 获取群成员失败：{self._format_send_failure(e)}")
            return

        members = [
            m for m in raw_members
            if isinstance(m, dict) and str(m.get("id") or "").strip() and not is_group_id(str(m.get("id") or ""))
        ]

        if q_clean:
            if not members:
                await say(f"没有找到匹配「{_esc(q_clean)}」的群成员。")
                return
            exact = next((m for m in members if str(m.get("id") or "").strip() == q_clean), None)
            if exact or len(members) == 1:
                chosen = exact or members[0]
                uid = str(chosen["id"]).strip()
                disp = self._known_remark(uid) or _member_name(chosen) or uid
                ok, err = await self._execute_pat(
                    chat_id, reply_to, thread_id, uid, target_name=disp, cmd_msg=msg.id,
                )
                if not ok:
                    await say(f"⚠️ 拍一拍失败：{err}")
                return
            buttons = self._pat_picker_buttons(
                members, chat_id=chat_id, thread_id=thread_id, cmd_msg=msg.id,
            )
            await say(f"找到多个匹配「<b>{_esc(q_clean)}</b>」的群成员，请点选要拍一拍的对象：", buttons=buttons)
            return

        # No reply and no keyword: show member picker (exclude self from member grid and show dedicated self button)
        await self._resolve_self_wxid()
        others = [m for m in members if str(m.get("id") or "").strip() != self._self_wxid]
        if not others and not self._self_wxid:
            await say("暂时没有获取到群成员，请直接回复对方消息发 <code>/pat</code> 或发 <code>/pat 成员名</code>。")
            return
        buttons = self._pat_picker_buttons(
            others, chat_id=chat_id, thread_id=thread_id, cmd_msg=msg.id, include_self=bool(self._self_wxid),
        )
        more_hint = (
            f"（仅展示前 {_PAT_PICK_LIMIT} 人，更多请发 <code>/pat 关键词</code>）"
            if len(others) > _PAT_PICK_LIMIT else ""
        )
        await say(
            f"👋 <b>拍一拍群成员</b>{more_hint}\n请点选要拍一拍的对象（也可直接回复对方消息发 <code>/pat</code>）：",
            buttons=buttons,
        )

    # ======================================================================
    # /jielong (群接龙)
    # ======================================================================
    def _group_note_buttons(self, msg: dict) -> list[list] | None:
        if not is_group_note_message(msg):
            return None
        tid = str(msg.get("threadId") or "")
        if not tid.endswith("@chatroom"):
            return None
        mid = self.store._norm_id(msg.get("id")) or ""
        cb = f"gnjoin:{mid}".encode("utf-8")
        if len(cb) > 64:
            cb = b"gnjoin:"
        return [[Button.inline("➕ 参与接龙", cb)]]

    def _prune_jielong_waits(self) -> None:
        now = time.monotonic()
        expired = [k for k, v in self._jielong_wait.items() if now > float(v.get("expires", 0))]
        for k in expired:
            self._jielong_wait.pop(k, None)

    async def _start_jielong_join_prompt(
        self,
        chat_id: int,
        thread_id: str,
        join_message_id: str,
        *,
        note_title: str = "",
        reply_to: int | None = None,
        cmd_msg: int | None = None,
    ) -> None:
        self._prune_jielong_waits()
        top = self._topic_for(chat_id, thread_id)
        topic_key = top or 0
        title_part = f"：<b>{_esc(_short(note_title, 40))}</b>" if note_title else ""
        text = (
            f"📋 <b>参与群接龙</b>{title_part}\n"
            "请直接发送你要接龙的<b>单行内容</b>（5 分钟内有效，发 <code>/cancel</code> 或点下方按钮取消）："
        )
        cancel_btn = [[Button.inline(
            "❌ 取消",
            self._make_ui_token({"action": "gn_cancel", "chat_id": chat_id, "topic_id": topic_key}),
        )]]
        prompt_msg = await self.bot.send_message(
            chat_id, text, parse_mode="html",
            reply_to=reply_to if reply_to is not None else top,
            buttons=cancel_btn, link_preview=False,
        )
        self._jielong_wait[(chat_id, topic_key)] = {
            "thread_id": thread_id,
            "join_message_id": join_message_id,
            "title": note_title,
            "prompt_msg_id": getattr(prompt_msg, "id", None),
            "cmd_msg": cmd_msg,
            "expires": time.monotonic() + _JIELONG_WAIT_TTL,
        }

    async def _on_group_note_join_callback(self, event, raw_mid: str) -> None:
        if event.sender_id != self.owner_id:
            await event.answer("只有桥接账号本人可以操作", alert=True)
            return
        if not self.wx_ready:
            await event.answer("微信尚未登录，请先 /wxlogin", alert=True)
            return
        chat_id = event.chat_id
        msg_id = _callback_msg_id(event)
        join_mid = (raw_mid or "").strip()
        thread_id = ""
        wx_msg: dict | None = None

        if msg_id is not None:
            entry = (
                self.store.wx_entry_for_tg(chat_id, msg_id, side="bot")
                or self.store.wx_entry_for_tg(chat_id, msg_id, side="user")
            )
            if entry:
                thread_id = entry[0]
                if not join_mid and entry[1]:
                    join_mid = entry[1]
                if not join_mid and entry[2]:
                    wx_msg = await self._lookup_wx_message(thread_id, entry[1], entry[2])
                    if wx_msg:
                        join_mid = self.store._norm_id(wx_msg.get("id")) or ""

        if join_mid and wx_msg is None:
            try:
                wx_msg = await self.wx.message(join_mid)
            except (WeChatError, Exception):
                wx_msg = None

        if wx_msg and not thread_id:
            thread_id = str(wx_msg.get("threadId") or "")
        if not thread_id and not self._is_forum_chat(chat_id):
            thread_id = self.store.thread_for_chat(chat_id) or self.store.thread_for_topic_group(chat_id) or ""

        if not thread_id.endswith("@chatroom"):
            await event.answer("仅普通微信群支持参与群接龙", alert=True)
            return
        if not join_mid:
            await event.answer("找不到该群接龙记录，请回复接龙消息发 /jielong 内容", alert=True)
            return

        note_title = ""
        if isinstance(wx_msg, dict):
            summary = wx_msg.get("summary")
            if isinstance(summary, dict) and summary.get("title"):
                note_title = str(summary["title"]).strip()
            elif wx_msg.get("body"):
                note_title = str(wx_msg["body"]).splitlines()[0].strip()

        await self._start_jielong_join_prompt(
            chat_id, thread_id, join_mid, note_title=note_title, reply_to=msg_id,
        )
        await event.answer("请直接发送接龙内容")

    async def _maybe_consume_jielong_reply(
        self,
        chat_id: int,
        thread_id: str,
        msg,
        cmd_name: str,
        *,
        raw_is_cmd: bool,
    ) -> bool:
        self._prune_jielong_waits()
        topic_key = self._topic_for(chat_id, thread_id) or 0
        key = (chat_id, topic_key)
        wait = self._jielong_wait.get(key)
        if not wait:
            return False
        if wait.get("thread_id") != thread_id:
            self._jielong_wait.pop(key, None)
            return False
        if cmd_name == "/cancel":
            self._jielong_wait.pop(key, None)
            await self._delete_cmd_msg(chat_id, msg.id)
            if wait.get("cmd_msg") is not None:
                await self._delete_cmd_msg(chat_id, wait["cmd_msg"])
            pid = wait.get("prompt_msg_id")
            deleted_prompt = False
            if pid is not None:
                try:
                    await self.bot.delete_messages(chat_id, [pid])
                    deleted_prompt = True
                except Exception as e:
                    log.debug("Could not delete cancelled jielong prompt %s in %s: %s", pid, chat_id, e)
            if not deleted_prompt:
                if pid is not None:
                    try:
                        await self.bot.edit_message(chat_id, pid, "已取消参与群接龙。", buttons=None)
                        return True
                    except Exception:
                        pass
                await self.bot.send_message(
                    chat_id, "已取消参与群接龙。", reply_to=await self._bot_reply_id(chat_id, msg.id),
                )
            return True
        if raw_is_cmd:
            self._jielong_wait.pop(key, None)
            return False
        if msg.media and not isinstance(msg.media, (types.MessageMediaWebPage, types.MessageMediaEmpty)):
            self._jielong_wait.pop(key, None)
            return False
        raw = (msg.message or "").strip()
        if not raw:
            return False
        if "\n" in raw or "\r" in raw:
            await self.bot.send_message(
                chat_id,
                "⚠️ 群接龙条目仅支持单行文本，请重新发送单行内容（或发 <code>/cancel</code> 取消）。",
                parse_mode="html",
                reply_to=await self._bot_reply_id(chat_id, msg.id),
            )
            return True
        if "]]>" in raw:
            await self.bot.send_message(
                chat_id,
                "⚠️ 群接龙内容不能包含 <code>]]&gt;</code>，请修改后重新发送（或发 <code>/cancel</code> 取消）。",
                parse_mode="html",
                reply_to=await self._bot_reply_id(chat_id, msg.id),
            )
            return True
        self._jielong_wait.pop(key, None)
        if not self.wx_ready:
            await self.bot.send_message(
                chat_id, "🔐 微信尚未登录，登录后再参与群接龙。",
                reply_to=await self._bot_reply_id(chat_id, msg.id),
            )
            return True
        ok, err = await self._execute_group_note(
            chat_id,
            thread_id,
            raw,
            join_message_id=wait["join_message_id"],
            cmd_msg=msg.id,
            bot_msg_id=wait.get("prompt_msg_id"),
        )
        if not ok:
            await self.bot.send_message(
                chat_id,
                f"⚠️ 参与群接龙失败：{err}",
                parse_mode="html",
                reply_to=await self._bot_reply_id(chat_id, msg.id),
            )
        elif wait.get("cmd_msg") is not None:
            await self._delete_card_temp_msgs(chat_id, wait["cmd_msg"], None)
        return True

    async def _recent_group_notes(self, thread_id: str, limit: int = 3) -> list[tuple[str, str]]:
        try:
            msgs = await self.wx.thread_messages(thread_id, limit=25)
        except (WeChatError, Exception):
            return []
        latest_by_note: dict[str, tuple[tuple[str, int], str, str]] = {}
        for idx, m in enumerate(msgs):
            if not is_group_note_message(m) or m.get("recall"):
                continue
            mid = self.store._norm_id(m.get("id"))
            if not mid:
                continue
            summary = m.get("summary") if isinstance(m.get("summary"), dict) else {}
            note_key = str(summary.get("noteId") or mid).strip() or mid
            title = str(summary.get("title") or "").strip()
            if not title and m.get("body"):
                title = str(m["body"]).splitlines()[0].strip()
            rank = (str(m.get("createdAt") or ""), idx)
            prev = latest_by_note.get(note_key)
            if prev is None or rank >= prev[0]:
                latest_by_note[note_key] = (rank, mid, title)
        ordered = sorted(latest_by_note.values(), key=lambda x: x[0], reverse=True)
        return [(mid, title) for _, mid, title in ordered[:limit]]

    async def _execute_group_note(
        self,
        chat_id: int,
        thread_id: str,
        entry_text: str,
        *,
        join_message_id: str | None = None,
        title: str | None = None,
        fmt: str | None = None,
        extra: str | None = None,
        cmd_msg: int | None = None,
        bot_msg_id: int | None = None,
        key: str = "",
    ) -> tuple[bool, str]:
        if not thread_id.endswith("@chatroom"):
            return False, "仅普通微信群支持群接龙"
        key = key or f"tg-gn-{chat_id}-{cmd_msg if cmd_msg is not None else secrets.token_hex(4)}"
        self.pending_sends[thread_id] += 1
        try:
            try:
                res = await self.wx.send_group_note(
                    thread_id,
                    entry_text,
                    key,
                    join_message_id=join_message_id,
                    title=title,
                    fmt=fmt,
                    extra=extra,
                )
            except WeChatError as e:
                return False, self._format_send_failure(e)
            if res.get("state") not in SEND_OK:
                return False, self._format_send_failure(res)

            local_id, server_id = self._extract_card_send_ids(res)
            if server_id:
                self.store.add_sent(thread_id, server_id)

            wx_msg = await self._lookup_wx_message(thread_id, local_id, server_id) if (local_id or server_id) else None
            if wx_msg is not None:
                local_id = self.store._norm_id(wx_msg.get("id")) or local_id
                server_id = self.store._norm_id(wx_msg.get("serverId")) or server_id
                if server_id:
                    self.store.add_sent(thread_id, server_id)

            if wx_msg is not None and is_group_note_message(wx_msg):
                html_text = self._body(wx_msg)
                gn_buttons = self._group_note_buttons(wx_msg)
            else:
                fb_summary: dict = {"kind": "group_note", "entries": [{"text": entry_text}]}
                if title:
                    fb_summary["title"] = title
                if fmt:
                    fb_summary["format"] = fmt
                if extra:
                    fb_summary["extra"] = extra
                fb_msg = {
                    "id": local_id or "",
                    "threadId": thread_id,
                    "type": APP,
                    "appMessageType": APP_GROUP_NOTE,
                    "direction": "outgoing",
                    "summary": fb_summary,
                    "body": entry_text,
                }
                html_text = (
                    f"📋 <b>已参与群接龙</b>\n• {_esc(entry_text)}"
                    if join_message_id else self._body(fb_msg)
                )
                gn_buttons = self._group_note_buttons(fb_msg) if local_id else None

            await self._delete_card_temp_msgs(chat_id, cmd_msg, bot_msg_id)
            top = self._topic_for(chat_id, thread_id)
            silent = bool(self.cfg.bridge.outgoing_silent)
            parts = _chunks(html_text)
            sent_msgs: list = []
            try:
                for i, part in enumerate(parts):
                    sent_msgs.append(await self.bot.send_message(
                        chat_id, part, parse_mode="html", reply_to=top, silent=silent,
                        buttons=gn_buttons if (gn_buttons and i == len(parts) - 1) else None,
                        link_preview=False,
                    ))
            except errors.RPCError as e:
                if _dead_chat(e) or _topic_gone(e) or not gn_buttons:
                    raise
                sent_msgs.clear()
                for part in parts:
                    sent_msgs.append(await self.bot.send_message(
                        chat_id, part, parse_mode="html", reply_to=top, silent=silent, link_preview=False,
                    ))

            for m in sent_msgs:
                if local_id or server_id:
                    self.store.map_message(chat_id, "bot", m.id, thread_id, local_id, server_id)
                    if chat_id < -1000000000000:
                        self.store.map_message(chat_id, "user", m.id, thread_id, local_id, server_id)
                    self._index_tg_fwd_msg(
                        chat_id, "bot", m, thread_id, local_id, server_id, sender_kind="bot",
                    )
                    if not self.bot_only:
                        self._pair(chat_id, _fingerprint(m), bot=(thread_id, local_id, server_id))

            if self.cfg.bridge.mark_read_on_reply:
                try:
                    await self.wx.mark_read(thread_id)
                except Exception:
                    pass
            return True, ""
        finally:
            self.pending_sends[thread_id] -= 1

    async def cmd_jielong(
        self,
        chat_id: int,
        reply_to: int | None,
        msg,
        thread_id: str,
        arg: str,
        *,
        tg_side: str,
    ) -> None:
        async def say(text: str, buttons=None):
            return await self.bot.send_message(
                chat_id, text, parse_mode="html", reply_to=reply_to, buttons=buttons, link_preview=False,
            )

        if not self.wx_ready:
            await say("🔐 微信尚未登录，登录后再发起或参与群接龙。")
            return
        if not thread_id.endswith("@chatroom"):
            await say("⚠️ 仅普通微信群支持群接龙（单聊和企业微信群暂不支持）。")
            return

        raw = arg.strip()
        reply_id = _reply_target(msg)

        if reply_id:
            entry = self.store.wx_entry_for_tg(chat_id, reply_id, side=tg_side)
            orig = None
            if entry and entry[0] == thread_id:
                orig = await self._lookup_wx_message(thread_id, entry[1], entry[2])
            if not orig or not is_group_note_message(orig):
                await say(
                    "⚠️ 你回复的不是群接龙消息。\n"
                    "• 参与接龙：请回复接龙消息发 <code>/jielong 你的内容</code>，或点消息下方的「➕ 参与接龙」；\n"
                    "• 发起新接龙：请直接发 <code>/jielong 标题 | 第一条</code>。"
                )
                return
            orig_mid = self.store._norm_id(orig.get("id"))
            if not orig_mid:
                await say("⚠️ 找不到原群接龙的消息 ID，请稍后重试。")
                return
            if not raw:
                summary = orig.get("summary") if isinstance(orig.get("summary"), dict) else {}
                title = str(summary.get("title") or "").strip()
                if not title and orig.get("body"):
                    title = str(orig["body"]).splitlines()[0].strip()
                await self._start_jielong_join_prompt(
                    chat_id, thread_id, orig_mid, note_title=title, reply_to=reply_to, cmd_msg=msg.id,
                )
                return
            if "\n" in raw or "\r" in raw:
                await say("⚠️ 群接龙条目仅支持单行文本，请不要包含换行。")
                return
            if "]]>" in raw:
                await say("⚠️ 群接龙内容不能包含 <code>]]&gt;</code>，请修改后重试。")
                return
            ok, err = await self._execute_group_note(
                chat_id, thread_id, raw, join_message_id=orig_mid, cmd_msg=msg.id,
            )
            if not ok:
                await say(f"⚠️ 参与群接龙失败：{err}")
            return

        parsed = _parse_jielong_start(raw)
        if parsed is not None:
            title, entry_text, fmt, extra = parsed
            if any(val and "]]>" in val for val in (title, entry_text, fmt, extra)):
                await say("⚠️ 群接龙内容不能包含 <code>]]&gt;</code>，请修改后重试。")
                return
            ok, err = await self._execute_group_note(
                chat_id,
                thread_id,
                entry_text,
                title=title,
                fmt=fmt,
                extra=extra,
                cmd_msg=msg.id,
            )
            if not ok:
                await say(f"⚠️ 发起群接龙失败：{err}")
            return

        recent = await self._recent_group_notes(thread_id, limit=3)
        buttons: list[list] = []
        for mid, title in recent:
            lbl = f"➕ 参与「{_short(title, 18)}」" if title else "➕ 参与最近接龙"
            cb = f"gnjoin:{mid}".encode("utf-8")
            if len(cb) <= 64:
                buttons.append([Button.inline(lbl, cb)])
            else:
                buttons.append([Button.inline(lbl, self._make_ui_token({
                    "action": "gn_join",
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "join_message_id": mid,
                    "title": title,
                }))])
        extra_hint = "\n\n👇 或点下方按钮直接参与最近的群接龙：" if buttons else ""
        await say(
            "📋 <b>群接龙用法</b>\n"
            "• <b>发起新接龙</b>（<code>|</code> 分隔或换行分隔）：\n"
            "  <code>/jielong 标题 | 第一条 [| 示例行 [| 补充说明]]</code>\n"
            "  或换行写：\n"
            "  <code>/jielong 标题\n第一条\n示例行（可选）\n补充说明（可选）</code>\n"
            "• <b>参与已有接龙</b>：回复接龙消息发 <code>/jielong 你的内容</code>，或点击接龙消息下方的「➕ 参与接龙」按钮。"
            f"{extra_hint}",
            buttons=buttons or None,
        )
