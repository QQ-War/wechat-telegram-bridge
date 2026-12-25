"""Managing WeChat groups from Telegram: /group card, create, rename, members, my name, mute, announcement, leave.

The daemon's group changes need an admin-scoped token; each returns an operation we wait on.
Visible changes (create, rename, members, leave) require an Idempotency-Key so a double tap or a retry never makes a
second change; repeatable settings changes (mute, my name, clear announcement) ignore any key on agent-wechat >= 4.1.0
(we still send a fresh key for compatibility with <= 4.0.0).
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import io
import json
import logging
import secrets

from telethon import Button

from .contacts import CONTACT_ERRORS
from .emojis import replace_wx_emojis
from .wechat import OP_DONE, OP_OK, WeChatError, _ext, is_group_id, is_wecom_group_id

log = logging.getLogger("groups")

# Commands handled here inside a bridged chat (group or topic).
GROUP_COMMANDS = (
    "/group", "/groupinfo", "/groupname", "/myname", "/announce", "/groupqr",
    "/invite", "/kick", "/mute", "/unmute", "/pin", "/unpin", "/fold", "/unfold", "/leave",
    "/pinmsg", "/pins",
)

GROUP_ERRORS = {
    "forbidden": "daemon 令牌没有 admin 权限，不能修改群（请给桥接用的令牌加上 admin 范围）",
    "insufficient_scope": "daemon 令牌没有 admin 权限，不能修改群（请给桥接用的令牌加上 admin 范围）",
    "needs_review": "结果未知：微信可能已经收到了请求。请在手机微信上确认，不要重复操作",
    "operation_interrupted": "操作被中断，请在手机微信上确认结果",
    "not_found": "找不到这个群（可能已经退出，或本地还没有同步）",
    "invalid_group_identity": "这不是一个有效的微信群",
    "ordinary_group_required": "只支持普通微信群（不支持企业微信群等）",
    "ordinary_contact_required": "只支持普通微信联系人",
    "ordinary_thread_required": "只支持普通微信联系人或群",
    "thread_session_unavailable": "这个会话暂时不可用，请稍后再试",
    "group_mutation_unavailable": "当前 agent-wechat 版本不支持修改群",
    "idempotency_key_conflict": "这个操作刚刚已经提交过，请先确认结果后再试",
    "idempotency_conflict": "幂等键冲突，请重新操作",
    "mutation_in_progress": "这个群还有一个修改在处理中，请稍后再试",
    "rejected": "微信拒绝了这个操作（可能没有权限）",
    "remote_rejected": "微信拒绝了这个操作（可能没有权限）",
    "failed": "微信没有完成这个操作",
    "cancelled": "操作已取消",
    "expired": "操作已过期，请重新操作",
    # agent-wechat v4.0.0: fine-grained 503 session & shutdown codes
    "service_stopping": "agent-wechat 服务正在停止或重启，请稍后再试",
    "session_superseded": "微信登录会话已更新，请稍后再试",
    "push_session_superseded": "微信连接状态已更新，请稍后再试",
    "authorization_generation_changed": "微信登录状态已变更，请重试",
    # agent-wechat v4.1.0
    "group_qr_code_unavailable": "暂时无法获取该群二维码，请稍后再试",
    # agent-wechat v4.3.0: thread folding
    "fold_requires_mute": "需要先开启「消息免打扰」，才能折叠该聊天",
    "thread_folding_unavailable": "当前会话或当前 agent-wechat 版本不支持折叠聊天",
    "wecom_unpin_rejected": "微信已接受折叠，但取消置顶被拒绝；同步完成后聊天仍会处于折叠状态，请稍后刷新确认",
    # agent-wechat v4.15.0: group administrators, join approval & group pins (#1433, #1403)
    "group_change_rejected": "微信拒绝了此群管理操作（通常仅群主可操作）",
    "group_change_uncertain": "群管理操作未收到微信确认，请刷新或重试",
    "group_member_not_found": "该成员不在当前群聊中",
    "group_pin_id_invalid": "群置顶 ID 无效",
    "group_pin_limit_reached": "当前群置顶已达 5 条上限",
    "group_pin_not_found": "找不到该条群置顶（可能已被取消）",
    "group_pin_rejected": "微信拒绝了此次群置顶操作（可能没有权限）",
    "group_pin_uncertain": "群置顶操作未收到微信确认，请重试",
    "group_pin_unsupported_message": "该消息类型暂不支持置顶到群顶部",
    "group_pins_unavailable": "暂时无法获取群置顶消息列表，请稍后重试",
}

PICK_PAGE = 10            # members shown per picker page (two per row)
PICK_MAX = 40             # WeChat takes at most 40 members per change
NAME_MAX_BYTES = 512      # group name / my display name limit
GROUP_REMARK_MAX_BYTES = 256   # private group remark limit (agent-wechat v4.1.0)
ANNOUNCEMENT_MAX_CHARS = 2000  # text-only group announcement limit (agent-wechat v4.1.0)
_SYSTEM_IDS = {
    "filehelper", "weixin", "fmessage", "medianote", "floatbottle",
    "newsapp", "qqmail", "qmessage", "@placeholder_foldgroup",
}
_GROUP_OPEN_PROMPT = "点击下方按钮在 Mini App 中打开"
_GROUP_SNAP_PREFIX = "group_snap:"
_GROUP_NOTICE_MAX_MEMBERS = 500
_GROUP_NOTICE_MAX_NAMES = 6
_GROUP_NOTICE_SILENT_SOURCES = frozenset({"native_mutation", "metadata_refresh"})
_GROUP_NOTICE_SILENT_ORIGINS = frozenset({"contact_sync", "profile_import"})


def _format_member_names(ids: list[str], names: dict[str, str], *, max_show: int = _GROUP_NOTICE_MAX_NAMES) -> str:
    labels = [str(names.get(uid) or uid).strip() or uid for uid in ids]
    if len(labels) <= max_show:
        return "、".join(labels)
    return f"{'、'.join(labels[:max_show])} 等 {len(labels)} 人"


def _esc(s) -> str:
    return html.escape(str(s or ""), quote=True)


def group_error(code: str | None) -> str:
    code = str(code or "unknown")
    return GROUP_ERRORS.get(code) or CONTACT_ERRORS.get(code) or code


def _api_error(e: WeChatError) -> str:
    if e.status == 403 and e.code not in GROUP_ERRORS:
        return GROUP_ERRORS["forbidden"]
    return group_error(e.code)


def _digest(*parts) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:16]


def _member_label(m: dict | None, uid: str = "") -> str:
    """Best human name on a member or contact dict, skipping values that merely echo `uid`."""
    if not m:
        return ""
    for key in ("remark", "displayName", "roomDisplayName", "nickname", "mentionName"):
        val = str(m.get(key) or "").strip()
        if val and val != uid:
            return val
    return ""


def _label(m: dict) -> str:
    """A member or contact as shown to me: my remark first (agent-wechat's `displayName`), then their own names."""
    uid = str(m.get("id") or m.get("username") or "").strip()
    return _member_label(m, uid) or uid or "?"


def _member_id(m) -> str:
    if isinstance(m, dict):
        return str(m.get("username") or m.get("id") or m.get("userId") or "")
    return str(m or "")


def op_outcome(op: dict, names: dict[str, str] | None = None) -> tuple[str, str]:
    """("ok" | "pending" | "review" | "failed", detail lines) for a finished (or still running) group change."""
    names = names or {}
    state = op.get("state") or "unknown"
    result = op.get("result") if isinstance(op.get("result"), dict) else {}
    if state in OP_OK:
        notes: list[str] = []
        odd = [m for m in result.get("members") or []
               if isinstance(m, dict) and m.get("status") not in (None, 0)]
        unconfirmed = [_member_id(m) for m in result.get("unconfirmedMembers") or [] if _member_id(m)]
        if odd:
            who = "、".join(_esc(names.get(_member_id(m)) or _member_id(m)) for m in odd)
            notes.append(f"⚠️ 以下成员没有直接加入（可能需要对方确认邀请，或无法添加）：{who}")
        if unconfirmed:
            who = "、".join(_esc(names.get(u) or u) for u in unconfirmed)
            notes.append(f"❔ 以下成员的结果未确认，请在手机微信上查看：{who}")
        return "ok", "\n".join(notes)
    if state == "needs_review":
        return "review", group_error("needs_review")
    if state not in OP_DONE:
        return "pending", "⏳ 微信还在处理，稍后点「查看结果」"
    err = op.get("error") if isinstance(op.get("error"), dict) else {}
    if result.get("remoteOutcome") == "unknown" and result.get("retryable") is True:
        # agent-wechat >= 4.1.0 reports a lost WeChat reply on repeatable settings changes
        # (mute, my-name, clear-announcement, remark, save-to-contacts) as a retryable failure.
        return "failed", "没有收到微信回执，结果不确定，请稍后重试"
    return "failed", group_error(result.get("code") or op.get("reason") or err.get("code") or state)


class GroupsMixin:
    """WeChat group management commands and their buttons. Mixed into Bridge."""

    # --- commands in a bridged chat -------------------------------------------------
    async def on_group_command(
        self, chat_id: int, reply_to: int | None, thread_id: str, cmd: str, arg: str,
        *, cmd_msg_id: int | None = None, reply_msg_id: int | None = None, tg_side: str = "bot",
    ) -> None:
        async def say(text: str, buttons=None) -> None:
            await self.bot.send_message(chat_id, text, parse_mode="html", buttons=buttons, reply_to=reply_to,
                                        link_preview=False)

        async def say_done(text: str) -> None:
            await self._reply_and_cleanup_cmd(
                chat_id, thread_id, cmd_msg_id, text,
                parse_mode="html", link_preview=False, label=f"{cmd} reply",
            )

        async def say_panel(text: str, buttons=None) -> None:
            await self._reply_and_cleanup_cmd(
                chat_id, thread_id, cmd_msg_id, text,
                parse_mode="html", buttons=buttons, link_preview=False,
                delay=self._panel_notice_ttl, label=f"{cmd} miniapp",
            )

        if not self.wx_ready:
            await say("🔐 微信尚未登录，登录后再管理群聊。")
            return
        is_group = is_group_id(thread_id)
        try:
            if cmd in ("/mute", "/unmute"):
                await self._cmd_mute(say, thread_id, cmd == "/mute", say_done=say_done)
                return
            if cmd in ("/pin", "/unpin"):
                await self._cmd_pin(say, thread_id, cmd == "/pin", say_done=say_done)
                return
            if cmd in ("/fold", "/unfold"):
                await self._cmd_fold(say, thread_id, cmd == "/fold", say_done=say_done)
                return
            if not is_group:
                if self.web_app is not None:
                    await say("这是单聊，不是微信群。可以在 <code>/info</code> 里设置消息免打扰、置顶或折叠聊天。")
                else:
                    await say("这是单聊，不是微信群。单聊里可以用 <code>/mute</code> / <code>/unmute</code> 设置免打扰，"
                              "<code>/pin</code> / <code>/unpin</code> 置顶会话，或 <code>/fold</code> / <code>/unfold</code> 折叠会话。")
                return
            wa = getattr(self, "web_app", None)
            if cmd in ("/group", "/groupinfo"):
                if wa is not None:
                    wa.maybe_prewarm_group(thread_id)
                    await say_panel(_GROUP_OPEN_PROMPT, [[Button.url("群聊管理", wa.group_link(thread_id))]])
                else:
                    text, buttons = await self.group_card(thread_id)
                    await say(text, buttons)
            elif cmd == "/groupname":
                if not arg.strip() and wa is not None:
                    wa.maybe_prewarm_group(thread_id)
                    await say_panel(_GROUP_OPEN_PROMPT, [[Button.url("群聊管理", wa.group_link(thread_id))]])
                else:
                    await self._cmd_rename(say, thread_id, arg, say_done=say_done)
            elif cmd == "/myname":
                if not arg.strip() and wa is not None:
                    wa.maybe_prewarm_group(thread_id)
                    await say_panel(_GROUP_OPEN_PROMPT, [[Button.url("群聊管理", wa.group_link(thread_id))]])
                else:
                    await self._cmd_my_name(say, thread_id, arg, say_done=say_done)
            elif cmd == "/announce":
                if not arg.strip() and wa is not None:
                    wa.maybe_prewarm_group(thread_id)
                    await say_panel(_GROUP_OPEN_PROMPT, [[Button.url("群公告", wa.group_link(thread_id, tab="announcement"))]])
                else:
                    await self._cmd_announce(say, thread_id, arg, say_done=say_done)
            elif cmd == "/groupqr":
                if wa is not None:
                    wa.maybe_prewarm_group(thread_id)
                    await say_panel(_GROUP_OPEN_PROMPT, [[Button.url("群二维码", wa.group_link(thread_id, tab="qr"))]])
                else:
                    await self._send_group_qr(chat_id, reply_to, thread_id, cmd_msg_id=cmd_msg_id)
            elif cmd == "/invite":
                if not arg.strip() and wa is not None:
                    wa.maybe_prewarm_group(thread_id)
                    await say_panel(_GROUP_OPEN_PROMPT, [[Button.url("邀请成员", wa.group_link(thread_id, tab="invite"))]])
                else:
                    text, buttons = await self._start_pick("invite", thread_id, arg, chat_id=chat_id, cmd_msg=cmd_msg_id)
                    await say(text, buttons)
            elif cmd == "/kick":
                if not arg.strip() and wa is not None:
                    wa.maybe_prewarm_group(thread_id)
                    await say_panel(_GROUP_OPEN_PROMPT, [[Button.url("移出成员", wa.group_link(thread_id, tab="kick"))]])
                else:
                    text, buttons = await self._start_pick("kick", thread_id, arg, chat_id=chat_id, cmd_msg=cmd_msg_id)
                    await say(text, buttons)
            elif cmd == "/leave":
                text, buttons = await self._leave_prompt(thread_id, chat_id=chat_id, cmd_msg=cmd_msg_id)
                await say(text, buttons)
            elif cmd == "/pinmsg":
                await self._cmd_pin_message(
                    say, chat_id, thread_id, reply_msg_id, tg_side,
                    say_done=say_done, cmd_msg_id=cmd_msg_id,
                )
            elif cmd == "/pins":
                await self._cmd_pins(say, say_panel, thread_id)
        except WeChatError as e:
            await say(f"⚠️ 操作失败：{_esc(_api_error(e))}")

    async def cmd_new_group(self, event, arg: str) -> None:
        """Private /newgroup 关键词 [关键词…] [| 群名]."""
        if not (arg or "").strip() and (wa := getattr(self, "web_app", None)) is not None:
            wa.maybe_prewarm_directory()
            await event.reply(
                _GROUP_OPEN_PROMPT,
                parse_mode="html",
                buttons=[[Button.url("发起群聊", wa.directory_link(tab="new_group"))]],
                link_preview=False,
            )
            return
        terms, name = arg, ""
        for sep in ("|", "｜"):
            if sep in arg:
                terms, _, name = arg.partition(sep)
                break
        name = name.strip()
        if len(name.encode()) > NAME_MAX_BYTES:
            await event.reply("群名太长了（最多 512 字节）")
            return
        try:
            text, buttons = await self._start_pick("create", "", terms.strip(), name=name)
        except WeChatError as e:
            text, buttons = f"⚠️ 操作失败：{_esc(_api_error(e))}", None
        await event.reply(text, parse_mode="html", buttons=buttons)

    async def _group_member_name(self, room: str, uid: str, member: dict | None = None,
                                 *, fresh: bool = False) -> str:
        """How to show one group member (owner/admin) to me: '我', my remark, their group name, nickname, or ID."""
        if uid and uid == self._self_wxid:
            return "我"
        remark, nick = await self._contact_names(uid, fresh=fresh)
        if remark:
            return remark
        if member is None:
            try:
                member = await self.wx.group_member(room, uid)
            except WeChatError:
                member = None
        if label := _member_label(member, uid):
            return label
        return nick or uid

    # --- the group card ------------------------------------------------------------------
    async def group_card(self, room: str, *, note: str = "", fresh_names: bool = False) -> tuple[str, list | None]:
        g = await self.wx.group(room)
        members: list[dict] = []
        try:
            members = await self.wx.group_members(room)
        except WeChatError as e:
            log.info("Could not list members of %s: %s", room, e.code)
        th: dict = {}
        try:
            th = await self.wx.thread(room)
        except WeChatError:
            th = {}
        can_fold = not is_wecom_group_id(room)
        folded = bool(th.get("folded")) if (can_fold and isinstance(th, dict)) else False
        members_by_id = {
            str(uid): m for m in members if (uid := m.get("id") or m.get("username"))
        }
        owner = str(g.get("ownerId") or "")
        admins = [str(a) for a in g.get("administratorIds") or [] if a and str(a) != owner]
        role_names: dict[str, str] = {}
        for uid in (owner, *admins[:5]):
            if uid and uid not in role_names:
                role_names[uid] = await self._group_member_name(
                    room, uid, members_by_id.get(uid), fresh=fresh_names)

        def who(uid: str) -> str:
            return _esc(role_names.get(uid) or uid)

        title = g.get("name") or g.get("displayName") or room
        lines = [f"👥 <b>{_esc(title)}</b>", f"ID：<code>{_esc(room)}</code>"]
        if (remark := g.get("remark")) and remark != title:
            lines.append(f"我的备注：{_esc(remark)}")
        if members:
            lines.append(f"成员：{len(members)} 人")
        if owner:
            lines.append(f"群主：{who(owner)}")
        if admins:
            shown = "、".join(who(a) for a in admins[:5]) + (f" 等 {len(admins)} 人" if len(admins) > 5 else "")
            lines.append(f"管理员：{shown}")
        lines.append(f"我的群昵称：{_esc(g.get('myDisplayName')) or '（未设置）'}")
        muted = g.get("muted")
        if muted is None and isinstance(th, dict) and isinstance(th.get("muted"), bool):
            muted = th["muted"]
        lines.append("消息免打扰：" + ("🔕 已开启" if muted else "🔔 未开启" if muted is False else "❔ 未知"))
        if can_fold and (muted or folded):
            lines.append("折叠群聊：" + ("📂 已折叠到「折叠的群聊」" if folded else "未折叠"))
        saved = g.get("savedToContacts")
        if saved is not None:
            lines.append("通讯录：" + ("⭐ 已保存到通讯录" if saved else "未保存"))
        join_approval = g.get("joinApproval")
        if isinstance(join_approval, bool):
            lines.append("群聊邀请确认：" + ("🔒 已开启" if join_approval else "未开启"))
        announcement = replace_wx_emojis((g.get("announcement") or "").strip())
        if announcement:
            short = announcement if len(announcement) <= 300 else announcement[:300] + "…"
            lines += ["", "📌 <b>群公告</b>", _esc(short)]
        in_group = g.get("isInGroup")
        if in_group is not False and members_by_id and self._self_wxid and self._self_wxid not in members_by_id:
            in_group = False
        if in_group is False:
            lines += ["", "⚠️ 你已经不在这个群里了。"]
        if note:
            lines += ["", note]
        lines += ["", "💡 <code>/groupname</code> 改群名 · <code>/myname</code> 改群昵称 · "
                      "<code>/remark</code> 改群备注 · <code>/announce</code> 发公告"]

        def tok(action: str, **kw) -> bytes:
            return self._make_ui_token({"action": action, "room": room, "title": title, **kw})

        buttons: list = [[
            Button.inline("🔔 关闭免打扰" if muted else "🔕 开启免打扰", tok("gp_mute", muted=not muted)),
            Button.inline("🔄 从微信刷新", tok("gp_refresh")),
        ]]
        if in_group is not False and can_fold and (muted or folded):
            buttons.append([
                Button.inline("📂 取消折叠" if folded else "📂 折叠该群聊", tok("gp_fold", folded=not folded)),
            ])
        if in_group is not False:
            buttons.append([
                Button.inline("✖️ 移出通讯录" if saved else "⭐ 保存到通讯录", tok("gp_save", saved=not saved)),
                Button.inline("📱 群二维码", tok("gp_qr")),
            ])
            buttons.append([Button.inline("➕ 邀请成员", tok("gp_pick", kind="invite")),
                            Button.inline("➖ 移出成员", tok("gp_pick", kind="kick"))])
            last = []
            if announcement:
                last.append(Button.inline("🧹 清空群公告", tok("gp_clear_ask")))
            if not is_wecom_group_id(room):
                last.append(Button.inline("📌 群置顶", tok("gp_pins_refresh")))
            last.append(Button.inline("🚪 退出群聊", tok("gp_leave_ask")))
            buttons.append(last)
        return "\n".join(lines), buttons

    # --- simple commands -------------------------------------------------------------------
    async def _cmd_mute(self, say, thread_id: str, muted: bool, *, say_done=None) -> None:
        key = f"grp-mute-{secrets.token_hex(8)}"
        op = await self.wx.set_thread_muted(thread_id, muted, key)
        status, detail = op_outcome(op)
        if status == "ok":
            if self.web_app is not None:
                if is_group_id(thread_id):
                    self.web_app.invalidate_group(thread_id)
                else:
                    self.web_app.invalidate_contact(thread_id)
            await (say_done or say)("🔕 已开启微信消息免打扰" if muted else "🔔 已关闭微信消息免打扰")
        else:
            await self._say_outcome(say, status, detail, str(op.get("id") or ""), "设置免打扰")

    async def _cmd_pin(self, say, thread_id: str, pinned: bool, *, say_done=None) -> None:
        key = f"grp-pin-{secrets.token_hex(8)}"
        op = await self.wx.set_thread_pinned(thread_id, pinned, key)
        status, detail = op_outcome(op)
        if status == "ok":
            if self.web_app is not None:
                if is_group_id(thread_id):
                    self.web_app.invalidate_group(thread_id)
                else:
                    self.web_app.invalidate_contact(thread_id)
            await (say_done or say)("📌 已置顶该微信会话" if pinned else "📌 已取消置顶该微信会话")
        else:
            await self._say_outcome(say, status, detail, str(op.get("id") or ""), "置顶会话")

    async def _cmd_fold(self, say, thread_id: str, folded: bool, *, say_done=None) -> None:
        what = "折叠会话" if folded else "取消折叠"
        if is_wecom_group_id(thread_id):
            await say(f"⚠️ {what}失败：{_esc(group_error('ordinary_group_required'))}")
            return
        op = await self.wx.set_thread_folded(thread_id, folded)
        status, detail = op_outcome(op)
        if status == "ok":
            if self.web_app is not None:
                if is_group_id(thread_id):
                    self.web_app.invalidate_group(thread_id)
                else:
                    self.web_app.invalidate_contact(thread_id)
            await (say_done or say)("📂 已折叠该微信会话到「折叠的群聊」" if folded else "📂 已取消折叠该微信会话")
        else:
            res = op.get("result") if isinstance(op.get("result"), dict) else {}
            if res.get("partial") and self.web_app is not None:
                if is_group_id(thread_id):
                    self.web_app.invalidate_group(thread_id)
                else:
                    self.web_app.invalidate_contact(thread_id)
            await self._say_outcome(say, status, detail, str(op.get("id") or ""), what)

    async def _cmd_pin_message(
        self, say, chat_id: int, room: str, reply_msg_id: int | None, tg_side: str,
        *, say_done=None, cmd_msg_id: int | None = None,
    ) -> None:
        if is_wecom_group_id(room):
            await say(f"⚠️ {GROUP_ERRORS['ordinary_group_required']}")
            return
        if not reply_msg_id:
            await say("📌 请<b>回复</b>一条群消息再发送 <code>/pinmsg</code>，将其置顶到微信群顶部（最多 5 条）。")
            return
        wx_msg_id = await self._resolve_replied_wx_msg_id(chat_id, reply_msg_id, room, tg_side)
        if not wx_msg_id:
            await say("⚠️ 找不到这条消息对应的微信记录，无法置顶。")
            return
        try:
            pin = await self.wx.pin_group_message(room, wx_msg_id)
        except WeChatError as e:
            if e.code == "group_pin_limit_reached":
                rep_payload: dict = {"action": "gp_pin_replace", "room": room, "msg_id": wx_msg_id, "chat_id": chat_id}
                cancel_payload: dict = {"action": "cancel", "chat_id": chat_id, "in_group": True}
                if cmd_msg_id is not None:
                    rep_payload["cmd_msg"] = cmd_msg_id
                    cancel_payload["cmd_msg"] = cmd_msg_id
                buttons = [[
                    Button.inline("📌 替换最早置顶", self._make_ui_token(rep_payload)),
                    Button.inline("❌ 取消", self._make_ui_token(cancel_payload)),
                ]]
                await say("📌 当前群置顶已达 5 条上限。是否替换最早的一条置顶消息？", buttons)
                return
            if e.status == 405 or (e.status == 404 and e.code in ("request_failed", "route_not_found")):
                await say("⚠️ 当前 agent-wechat 版本暂不支持群置顶消息，请升级到 v4.15.0 或更高版本。")
                return
            await say(f"⚠️ 置顶消息失败：{_esc(_api_error(e))}")
            return
        summary = replace_wx_emojis(str((pin or {}).get("summary") or "").strip())
        short = summary if len(summary) <= 80 else summary[:80] + "…"
        await (say_done or say)(
            "📌 已置顶该消息到群顶部" + (f"：{_esc(short)}" if short else "")
        )

    async def _group_pins_card(self, room: str, *, note: str = "") -> tuple[str, list | None]:
        try:
            items = await self.wx.group_pins(room)
        except WeChatError as e:
            if e.status == 405 or (e.status == 404 and e.code in ("request_failed", "route_not_found")):
                return "⚠️ 当前 agent-wechat 版本暂不支持群置顶消息，请升级到 v4.15.0 或更高版本。", None
            raise
        g: dict = {}
        try:
            g = await self.wx.group(room)
        except WeChatError:
            g = {}
        is_mgr = not bool(self._not_manager(g)) if g else True
        lines = [f"📌 <b>群置顶消息</b>（{len(items)}/5）"]
        if not items:
            lines += ["", "暂无群置顶消息。", "💡 在群里回复消息发送 <code>/pinmsg</code> 即可置顶到群顶部。"]
        else:
            lines.append("")
            for idx, item in enumerate(items, 1):
                if not isinstance(item, dict):
                    continue
                summary = replace_wx_emojis(str(item.get("summary") or "").strip()) or "（无文字摘要）"
                if len(summary) > 100:
                    summary = summary[:100] + "…"
                sender_id = str(item.get("senderId") or "").strip()
                who = await self._group_member_name(room, sender_id) if sender_id else ""
                line = f"{idx}. {_esc(summary)}"
                if who:
                    line += f"  <i>— {_esc(replace_wx_emojis(who))}</i>"
                lines.append(line)
        if note:
            lines += ["", note]

        buttons: list = []
        if is_mgr and items:
            row: list = []
            for idx, item in enumerate(items, 1):
                pid = item.get("id") if isinstance(item, dict) else None
                if isinstance(pid, int) and not isinstance(pid, bool):
                    row.append(Button.inline(
                        f"✖️ 移除第 {idx} 条",
                        self._make_ui_token({"action": "gp_unpin", "room": room, "pin_id": pid}),
                    ))
                    if len(row) == 2:
                        buttons.append(row)
                        row = []
            if row:
                buttons.append(row)
        buttons.append([
            Button.inline("🔄 刷新", self._make_ui_token({"action": "gp_pins_refresh", "room": room})),
            Button.inline("↩️ 群资料", self._make_ui_token({"action": "gp_card", "room": room})),
        ])
        return "\n".join(lines), buttons

    async def _cmd_pins(self, say, say_panel, room: str) -> None:
        if is_wecom_group_id(room):
            await say(f"⚠️ {GROUP_ERRORS['ordinary_group_required']}")
            return
        wa = getattr(self, "web_app", None)
        if wa is not None:
            wa.maybe_prewarm_group(room)
            await say_panel(_GROUP_OPEN_PROMPT, [[Button.url("群置顶消息", wa.group_link(room, tab="pins"))]])
            return
        text, buttons = await self._group_pins_card(room)
        await say(text, buttons)

    async def _cmd_rename(self, say, room: str, arg: str, *, say_done=None) -> None:
        name = " ".join(arg.split())
        if not name:
            try:
                current = (await self.wx.group(room)).get("name") or ""
            except WeChatError:
                current = ""
            await say("✏️ <b>修改微信群名</b>\n\n用法：<code>/groupname 新群名</code>"
                      + (f"\n当前群名：{_esc(current)}" if current else "")
                      + "\n\n群里所有人都会看到改名提示；群主开启了「仅群主可改群名」时只有群主能改。")
            return
        if len(name.encode()) > NAME_MAX_BYTES:
            await say("群名太长了（最多 512 字节）")
            return
        key = f"grp-rename-{secrets.token_hex(8)}"
        op = await self.wx.rename_group(room, name, key)
        status, detail = op_outcome(op)
        if status == "ok":
            await (say_done or say)(f"✅ 已把微信群名改为「{_esc(name)}」")
        else:
            await self._say_outcome(say, status, detail, str(op.get("id") or ""), "修改群名")

    async def _cmd_my_name(self, say, room: str, arg: str, *, say_done=None) -> None:
        name = " ".join(arg.split())
        if not name:
            try:
                current = (await self.wx.group(room)).get("myDisplayName") or ""
            except WeChatError:
                current = ""
            await say("🏷 <b>修改我在本群的昵称</b>\n\n"
                      "用法：<code>/myname 新昵称</code>（发送 <code>/myname -</code> 清除）\n"
                      f"当前：{_esc(current) or '（未设置）'}")
            return
        target = "" if name in ("-", "－") else name
        if len(target.encode()) > NAME_MAX_BYTES:
            await say("昵称太长了（最多 512 字节）")
            return
        what = "修改群昵称" if target else "清除群昵称"
        key = f"grp-myname-{secrets.token_hex(8)}"
        op = await self.wx.set_my_group_name(room, target, key)
        status, detail = op_outcome(op)
        if status == "ok":
            self._forget_names(room)
            await (say_done or say)(f"✅ 已把我在本群的昵称改为「{_esc(target)}」" if target else "✅ 已清除我在本群的昵称")
        else:
            await self._say_outcome(say, status, detail, str(op.get("id") or ""), what, forget_room=room)

    async def _cmd_group_remark(self, say, room: str, arg: str, *, say_done=None) -> None:
        if is_wecom_group_id(room):
            await say(f"⚠️ {GROUP_ERRORS['ordinary_group_required']}")
            return
        raw = arg.strip()
        try:
            g = await self.wx.group(room)
        except WeChatError as e:
            await say(f"⚠️ 读取群资料失败：{_esc(_api_error(e))}")
            return
        current = str(g.get("remark") or "").strip()
        if not raw:
            now = f"当前群备注：<b>{_esc(current)}</b>" if current else "当前没有群备注"
            await say(f"{now}\n\n发送 <code>/remark 新备注</code> 修改群备注（仅自己可见），<code>/remark -</code> 清除。")
            return
        target = "" if raw in ("-", "－") else raw
        if len(target.encode()) > GROUP_REMARK_MAX_BYTES:
            await say(f"群备注太长了（最多 {GROUP_REMARK_MAX_BYTES} 字节）")
            return
        if target == current:
            await (say_done or say)("群备注没有变化。")
            return
        what = "修改群备注" if target else "清除群备注"
        try:
            op = await self.wx.set_group_remark(room, target)
        except WeChatError as e:
            await say(f"⚠️ {what}失败：{_esc(_api_error(e))}")
            return
        status, detail = op_outcome(op)
        if status == "ok":
            self._forget_names(room)
            noun = self._thread_noun(room)
            done = f"已把群备注改为 <b>{_esc(target)}</b>" if target else "已清除群备注"
            follow = f"，{noun}标题会跟着更新" if self.cfg.bridge.auto_rename else ""
            await (say_done or say)(f"✅ {done}（仅自己可见）{follow}。")
            await self.on_wx_profile_changed(room, asked=True)
        else:
            await self._say_outcome(say, status, detail, str(op.get("id") or ""), what)

    async def _cmd_announce(self, say, room: str, arg: str, *, say_done=None) -> None:
        text = arg.strip()
        if not text:
            try:
                current = replace_wx_emojis((await self.wx.group(room)).get("announcement") or "").strip()
            except WeChatError:
                current = ""
            msg = (
                "📢 <b>发布微信群公告</b>\n\n"
                f"用法：<code>/announce 公告内容</code>（支持换行，最多 {ANNOUNCEMENT_MAX_CHARS} 字）\n"
                "发送 <code>/announce -</code> 可清空群公告。\n"
                "仅群主和群管理员可操作，发布后会通知群内所有成员。"
            )
            if current:
                short = current if len(current) <= 300 else current[:300] + "…"
                msg += f"\n\n📌 <b>当前群公告</b>\n{_esc(short)}"
            await say(msg)
            return
        g = await self.wx.group(room)
        if why := self._not_manager(g):
            await say(f"⚠️ {why}")
            return
        if text in ("-", "－"):
            op = await self.wx.clear_group_announcement(room, f"grp-clear-{secrets.token_hex(8)}")
            status, detail = op_outcome(op)
            if status == "ok":
                await (say_done or say)("🧹 已清空群公告。")
            else:
                await self._say_outcome(say, status, detail, str(op.get("id") or ""), "清空群公告")
            return
        if len(text) > ANNOUNCEMENT_MAX_CHARS:
            await say(f"群公告太长了（最多 {ANNOUNCEMENT_MAX_CHARS} 字）")
            return
        key = f"grp-announce-{secrets.token_hex(8)}"
        op = await self.wx.set_group_announcement(room, text, key)
        status, detail = op_outcome(op)
        if status == "ok":
            await (say_done or say)("📢 已发布群公告。")
        else:
            await self._say_outcome(say, status, detail, str(op.get("id") or ""), "发布群公告")

    async def _send_group_qr(
        self, chat_id: int, reply_to: int | None, room: str, title: str = "",
        *, cmd_msg_id: int | None = None,
    ) -> None:
        data, mime, _qr_url = await self.wx.group_qr_code(room)
        if not title:
            try:
                g = await self.wx.group(room)
                title = g.get("displayName") or g.get("name") or room
            except WeChatError:
                title = room
        ext = _ext(mime)
        if ext == ".bin":
            ext = ".png"
        buf = io.BytesIO(data)
        buf.name = f"group-qr{ext}"
        caption = f"📱 <b>{_esc(title)}</b> 群邀请二维码\n\n有效期约 7 天，实时从微信获取，不会本地保存。"
        deleted = await self._delete_cmd_msg(chat_id, cmd_msg_id) if cmd_msg_id is not None else False
        top = self._topic_for(chat_id, room)
        target = top if deleted else (reply_to if reply_to is not None else top)
        kw: dict = {"caption": caption, "parse_mode": "html", "silent": True}
        if target is not None:
            kw["reply_to"] = target
        sent = await self.bot.send_file(chat_id, buf, **kw)
        if sent is not None and getattr(sent, "id", None) is not None:
            self._schedule_delete_notice(chat_id, sent.id, self._panel_notice_ttl, label="/groupqr reply")

    def _check_buttons(self, op_id: str, what: str, *, forget_room: str = "") -> list | None:
        if not op_id:
            return None
        payload: dict = {"action": "gp_check", "op_id": op_id, "what": what}
        if forget_room:
            payload["forget_room"] = forget_room
        return [[Button.inline("🔄 查看结果", self._make_ui_token(payload))]]

    async def _say_outcome(self, say, status: str, detail: str, op_id: str, what: str,
                           *, forget_room: str = "") -> None:
        buttons = (
            self._check_buttons(op_id, what, forget_room=forget_room)
            if status in ("pending", "review") else None
        )
        await say(f"⚠️ {what}：{_esc(detail)}" if status == "failed" else f"{what}：{_esc(detail)}", buttons)

    async def _leave_prompt(
        self, room: str, title: str = "", *, chat_id: int | None = None, cmd_msg: int | None = None,
    ) -> tuple[str, list]:
        if not title:
            try:
                g = await self.wx.group(room)
                title = g.get("name") or g.get("displayName") or room
            except WeChatError:
                title = room
        noun = self._thread_noun(room)
        leave_payload: dict = {"action": "gp_leave", "room": room, "title": title, "key": f"grp-leave-{secrets.token_hex(8)}"}
        cancel_payload: dict = {"action": "cancel"}
        if chat_id is not None:
            leave_payload["chat_id"] = chat_id
            cancel_payload["chat_id"] = chat_id
            cancel_payload["in_group"] = True
        if cmd_msg is not None:
            leave_payload["cmd_msg"] = cmd_msg
            cancel_payload["cmd_msg"] = cmd_msg
        buttons = [[
            Button.inline("🚪 确认退出", self._make_ui_token(leave_payload)),
            Button.inline("↩️ 取消", self._make_ui_token(cancel_payload)),
        ]]
        return (f"确定要退出微信群 <b>{_esc(title)}</b> 吗？\n\n退出后聊天记录仍会保留，当前 Telegram {noun}的绑定也不变；"
                "想再回来需要群成员重新邀请你。", buttons)

    # --- member picker (invite / kick / create) -------------------------------------------
    async def _start_pick(
        self, kind: str, room: str, query: str, *, name: str = "",
        chat_id: int | None = None, cmd_msg: int | None = None,
    ) -> tuple[str, list | None]:
        group: dict = {}
        if kind == "kick":
            group = await self.wx.group(room)
            if why := self._not_manager(group):
                return f"⚠️ {why}", None
            members = await self.wx.group_members(room, search=query or None)
            items = [{"id": str(m["id"]), "label": (self._known_remark(str(m["id"])) or _label(m))
                      + (" 👑" if m.get("id") == group.get("ownerId") else "")}
                     for m in members if m.get("id") and m.get("id") != self._self_wxid]
            preselect: set[str] = set()
        else:
            exclude: set[str] = set()
            if kind == "invite":
                try:
                    exclude = {str(m.get("id")) for m in await self.wx.group_members(room)}
                except WeChatError:
                    pass
            items, preselect = await self._friend_candidates(query, exclude)
        if not items:
            if kind == "kick":
                return ("没有匹配的群成员" if query else "没有可以移出的群成员"), None
            hint = ("没有找到匹配的微信好友" if query else "最近没有可选的单聊好友") + \
                "，可以换个关键词再发一次（例如 <code>{} 张三 李四</code>）。".format(
                    "/invite" if kind == "invite" else "/newgroup")
            return hint, None
        if len(self._group_picks) >= 50:
            for k in list(self._group_picks)[:25]:
                self._group_picks.pop(k, None)
        pid = secrets.token_hex(5)
        pick = {"id": pid, "kind": kind, "room": room, "name": name, "items": items[:200],
                "selected": [i["id"] for i in items if i["id"] in preselect][:PICK_MAX], "page": 0,
                "title": group.get("name") or group.get("displayName") or "",
                "chat_id": chat_id, "cmd_msg": cmd_msg}
        self._group_picks[pid] = pick
        return self._pick_view(pick)

    def _not_manager(self, group: dict) -> str:
        """Why this account may not remove members / clear the announcement, when the saved data can tell."""
        me, owner = self._self_wxid, group.get("ownerId")
        admins = group.get("administratorIds")
        if not me or not owner or admins is None:
            return ""
        if me == owner or me in admins:
            return ""
        return "只有群主或群管理员可以这样做"

    async def _friend_candidates(self, query: str, exclude: set[str]) -> tuple[list[dict], set[str]]:
        items: list[dict] = []
        seen: set[str] = set(exclude)
        preselect: set[str] = set()

        def ok(c: dict) -> bool:
            cid = str(c.get("id") or "")
            category = (c.get("classification") or {}).get("category")
            return bool(cid) and cid not in seen and not is_group_id(cid) and not cid.startswith("gh_") \
                and cid not in _SYSTEM_IDS and cid != self._self_wxid and category not in ("business", "system") \
                and c.get("blocked") is not True

        def add(c: dict) -> None:
            cid = str(c["id"])
            seen.add(cid)
            items.append({"id": cid, "label": _label(c)})

        terms = query.split()
        if not terms:
            for t in await self.wx.list_threads(limit=40):
                if t.get("kind") != "group" and ok(t):
                    add(t)
            return items[:30], preselect
        for term in terms:
            found = [c for c in await self.wx.search_contacts(term, limit=10, relation="friend")
                     if c.get("relation", "friend") == "friend"]
            for c in found:
                if ok(c):
                    add(c)
            # A keyword that names exactly one friend is ticked already.
            exact = [c for c in found if term.lower() in {str(c.get(k) or "").lower() for k in
                                                          ("displayName", "remark", "nickname", "alias", "id")}]
            single = exact if len(exact) == 1 else found if len(found) == 1 else []
            if single and any(i["id"] == str(single[0].get("id")) for i in items):
                preselect.add(str(single[0]["id"]))
        return items, preselect

    def _pick_view(self, pick: dict, note: str = "") -> tuple[str, list]:
        kind, items, selected = pick["kind"], pick["items"], pick["selected"]
        labels = {i["id"]: i["label"] for i in items}
        pages = max(1, -(-len(items) // PICK_PAGE))
        page = min(max(0, pick["page"]), pages - 1)
        pick["page"] = page
        if kind == "invite":
            head = "➕ <b>邀请好友进群</b>" + (f"：{_esc(pick['title'])}" if pick.get("title") else "")
        elif kind == "kick":
            head = "➖ <b>移出群成员</b>" + (f"：{_esc(pick['title'])}" if pick.get("title") else "")
        else:
            head = "👥 <b>新建微信群</b>" + (f"：{_esc(pick['name'])}" if pick.get("name") else "")
        lines = [head, "", "点名字勾选，选好后点下方确认。"]
        if kind == "create":
            lines.append("至少要选 2 位好友（不含你自己）" + ("" if pick.get("name") else "；不填群名时微信会用成员名字命名") + "。")
        if kind == "invite":
            lines.append("开启了「群聊邀请确认」的群，需要群主同意后对方才会进群。")
        if selected:
            lines += ["", f"已选 {len(selected)} 人：" + "、".join(_esc(labels.get(s, s)) for s in selected[:20])
                      + ("…" if len(selected) > 20 else "")]
        lines.append("\n💡 名单里没有要找的人？换个关键词重新发 <code>{}</code>。".format(
            {"invite": "/invite 关键词", "kick": "/kick 关键词", "create": "/newgroup 关键词 关键词 | 群名"}[kind]))
        if note:
            lines += ["", note]

        def tok(action: str, **kw) -> bytes:
            return self._make_ui_token({"action": action, "pick": pick["id"], **kw})

        chunk = list(enumerate(items))[page * PICK_PAGE:(page + 1) * PICK_PAGE]
        buttons: list = []
        row: list = []
        for idx, item in chunk:
            mark = "✅" if item["id"] in selected else "⬜"
            row.append(Button.inline(f"{mark} {item['label'][:20]}", tok("gp_toggle", i=idx)))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        if pages > 1:
            buttons.append([Button.inline("◀️", tok("gp_page", page=page - 1)),
                            Button.inline(f"{page + 1}/{pages}", tok("gp_page", page=page)),
                            Button.inline("▶️", tok("gp_page", page=page + 1))])
        verb = {"invite": "➕ 邀请", "kick": "⚠️ 移出", "create": "👥 建群"}[kind]
        buttons.append([Button.inline(f"{verb}（{len(selected)} 人）", tok("gp_pick_go")),
                        Button.inline("❌ 取消", tok("gp_pick_cancel"))])
        return "\n".join(lines), buttons

    # --- button presses -------------------------------------------------------------------
    async def on_group_ui(self, event, payload: dict) -> None:
        if not self.wx_ready:
            await event.answer("微信还没有登录，请先 /wxlogin", alert=True)
            return
        action = payload.get("action")
        handler = {
            "gp_mute": self._ui_mute,
            "gp_fold": self._ui_fold,
            "gp_save": self._ui_save,
            "gp_qr": self._ui_qr,
            "gp_refresh": self._ui_refresh,
            "gp_card": self._ui_card,
            "gp_pick": self._ui_pick_open,
            "gp_toggle": self._ui_pick_toggle,
            "gp_page": self._ui_pick_page,
            "gp_pick_go": self._ui_pick_go,
            "gp_pick_cancel": self._ui_pick_cancel,
            "gp_clear_ask": self._ui_clear_ask,
            "gp_clear": self._ui_clear,
            "gp_leave_ask": self._ui_leave_ask,
            "gp_leave": self._ui_leave,
            "gp_unlink": self._ui_unlink,
            "gp_check": self._ui_check,
            "gp_pin_replace": self._ui_pin_replace,
            "gp_unpin": self._ui_unpin,
            "gp_pins_refresh": self._ui_pins_refresh,
        }.get(action)
        if handler is None:
            await event.answer()
            return
        try:
            await handler(event, payload)
        except WeChatError as e:
            await self._edit_ui_msg(event, f"⚠️ 操作失败：{_esc(_api_error(e))}")
        except Exception as e:
            log.exception("Group action %s failed", action)
            await self._edit_ui_msg(event, f"⚠️ 操作失败：{_esc(type(e).__name__)}")

    def _back(self, p: dict) -> list:
        return [Button.inline("↩️ 返回群资料", self._make_ui_token({"action": "gp_card", "room": p["room"]}))]

    async def _ui_card(self, event, p: dict, note: str = "") -> None:
        await event.answer()
        text, buttons = await self.group_card(p["room"], note=note)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_mute(self, event, p: dict) -> None:
        muted = bool(p.get("muted"))
        await event.answer("正在设置…")
        key = f"grp-mute-{secrets.token_hex(8)}"
        op = await self.wx.set_thread_muted(p["room"], muted, key)
        status, detail = op_outcome(op)
        if status == "ok" and self.web_app is not None:
            self.web_app.invalidate_group(p["room"])
        note = ("🔕 已开启消息免打扰" if muted else "🔔 已关闭消息免打扰") if status == "ok" else f"⚠️ {_esc(detail)}"
        text, buttons = await self.group_card(p["room"], note=note)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_fold(self, event, p: dict) -> None:
        folded = bool(p.get("folded"))
        await event.answer("正在设置…")
        op = await self.wx.set_thread_folded(p["room"], folded)
        status, detail = op_outcome(op)
        if status == "ok" and self.web_app is not None:
            self.web_app.invalidate_group(p["room"])
        note = ("📂 已折叠到「折叠的群聊」" if folded else "📂 已取消折叠") if status == "ok" else f"⚠️ {_esc(detail)}"
        text, buttons = await self.group_card(p["room"], note=note)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_save(self, event, p: dict) -> None:
        saved = bool(p.get("saved"))
        await event.answer("正在设置…")
        op = await self.wx.set_group_saved_to_contacts(p["room"], saved)
        status, detail = op_outcome(op)
        note = ("⭐ 已保存到通讯录" if saved else "已从通讯录移除") if status == "ok" else f"⚠️ {_esc(detail)}"
        text, buttons = await self.group_card(p["room"], note=note)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_qr(self, event, p: dict) -> None:
        await event.answer("正在获取群二维码…")
        room = p["room"]
        dest = self._dest_for_thread(room)
        if dest is not None:
            chat_id, reply_to = dest
        else:
            chat_id = getattr(event, "chat_id", None)
            reply_to = self._topic_for(chat_id, room) if chat_id is not None else None
        if chat_id is None:
            await self._edit_ui_msg(event, "⚠️ 无法确定发送目标，请直接在群里发送 <code>/groupqr</code>。")
            return
        try:
            await self._send_group_qr(chat_id, reply_to, room, p.get("title") or "")
        except WeChatError as e:
            text, buttons = await self.group_card(room, note=f"⚠️ 获取群二维码失败：{_esc(_api_error(e))}")
            await self._edit_ui_msg(event, text, buttons)

    async def _ui_refresh(self, event, p: dict) -> None:
        await event.answer("正在从微信刷新…")
        notes = []
        for members, what in ((False, "群资料"), (True, "成员名单")):
            try:
                status, detail = op_outcome(await self.wx.refresh_group(p["room"], members=members))
            except WeChatError as e:
                status, detail = "failed", _api_error(e)
            if status != "ok":
                notes.append(f"⚠️ 刷新{what}：{_esc(detail)}")
        self._forget_names(p["room"])
        text, buttons = await self.group_card(p["room"], note="\n".join(notes) or "✅ 已从微信刷新", fresh_names=True)
        await self._edit_ui_msg(event, text, buttons)

    def _pick_for(self, p: dict) -> dict | None:
        return self._group_picks.get(p.get("pick") or "")

    async def _ui_pick_open(self, event, p: dict) -> None:
        await event.answer()
        text, buttons = await self._start_pick(p["kind"], p["room"], "")
        await self._edit_ui_msg(event, text, buttons or [self._back(p)])

    async def _ui_pick_toggle(self, event, p: dict) -> None:
        pick = self._pick_for(p)
        if pick is None or pick.get("busy"):
            await event.answer("这个名单已过期，请重新发送命令" if pick is None else "正在处理…", alert=pick is None)
            return
        i = int(p.get("i", -1))
        if not 0 <= i < len(pick["items"]):
            await event.answer()
            return
        cid = pick["items"][i]["id"]
        if cid in pick["selected"]:
            pick["selected"].remove(cid)
        elif len(pick["selected"]) >= PICK_MAX:
            await event.answer(f"一次最多选 {PICK_MAX} 人", alert=True)
            return
        else:
            pick["selected"].append(cid)
        await event.answer()
        await self._edit_ui_msg(event, *self._pick_view(pick))

    async def _ui_pick_page(self, event, p: dict) -> None:
        pick = self._pick_for(p)
        if pick is None:
            await event.answer("这个名单已过期，请重新发送命令", alert=True)
            return
        await event.answer()
        if int(p.get("page", 0)) == pick["page"]:
            return
        pick["page"] = int(p.get("page", 0))
        await self._edit_ui_msg(event, *self._pick_view(pick))

    async def _ui_pick_cancel(self, event, p: dict) -> None:
        pick = self._group_picks.pop(p.get("pick") or "", None)
        await event.answer("已取消")
        cb_chat = (pick.get("chat_id") if pick else None) or getattr(event, "chat_id", None)
        cb_mid = (
            getattr(event, "message_id", None)
            or getattr(event, "msg_id", None)
            or getattr(getattr(event, "original_update", None), "msg_id", None)
        )
        in_group = (pick is not None and pick.get("kind") != "create") or (isinstance(cb_chat, int) and cb_chat < 0)
        if in_group and isinstance(cb_chat, int):
            if pick and pick.get("cmd_msg") is not None:
                await self._delete_cmd_msg(cb_chat, pick["cmd_msg"])
            if isinstance(cb_mid, int):
                try:
                    await self.bot.delete_messages(cb_chat, [cb_mid])
                    return
                except Exception as e:
                    log.debug("Could not delete cancelled group picker %s in %s: %s", cb_mid, cb_chat, e)
        await self._edit_ui_msg(event, "已取消操作。")

    async def _ui_pick_go(self, event, p: dict) -> None:
        pick = self._pick_for(p)
        if pick is None:
            await event.answer("这个名单已过期，请重新发送命令", alert=True)
            return
        if pick.get("busy"):
            await event.answer("正在处理…")
            return
        kind, chosen = pick["kind"], list(pick["selected"])
        need = 2 if kind == "create" else 1
        if len(chosen) < need:
            await event.answer("至少要选 2 位好友" if kind == "create" else "请先勾选成员", alert=True)
            return
        labels = {i["id"]: i["label"] for i in pick["items"]}
        who = "、".join(labels.get(c, c) for c in chosen[:10]) + ("…" if len(chosen) > 10 else "")
        # Same pick + same selection = same key: a double tap or a retry never makes a second change.
        key = f"grp-{kind}-{pick['id']}-{_digest(*sorted(chosen), pick.get('name') or '')}"
        pick["busy"] = True
        await event.answer("正在提交…")
        verb = {"invite": "邀请", "kick": "移出", "create": "创建群聊"}[kind]
        await self._edit_ui_msg(event, f"⏳ 正在{verb}：{_esc(who)}…")
        try:
            if kind == "invite":
                op = await self.wx.add_group_members(pick["room"], chosen, key)
            elif kind == "kick":
                op = await self.wx.remove_group_members(pick["room"], chosen, key)
            else:
                op = await self.wx.create_group(chosen, pick.get("name") or None, key)
        except WeChatError as e:
            pick["busy"] = False
            await self._edit_ui_msg(event, *self._pick_view(pick, f"⚠️ {verb}失败：{_esc(_api_error(e))}"))
            return
        pick["busy"] = False
        status, detail = op_outcome(op, labels)
        if status == "failed":
            await self._edit_ui_msg(event, *self._pick_view(pick, f"⚠️ {verb}失败：{_esc(detail)}"))
            return
        self._group_picks.pop(pick["id"], None)
        if status != "ok":
            await self._edit_ui_msg(event, f"{verb}：{_esc(detail)}", self._check_buttons(str(op.get("id") or ""), verb))
            return
        if kind == "create":
            result = op.get("result") if isinstance(op.get("result"), dict) else {}
            gid = str(result.get("groupId") or result.get("roomId") or "")
            title = pick.get("name") or result.get("name") or who
            text = f"✅ 已创建微信群 <b>{_esc(title)}</b>（{len(chosen)} 位好友）"
            if gid:
                text += f"\n<code>{_esc(gid)}</code>"
            text += f"\n{detail}" if detail else ""
            buttons = None
            if gid:
                buttons = [await self._open_chat_button(gid, title, kind="group")]
            await self._edit_ui_msg(event, text, buttons)
            return
        text = (f"✅ 已邀请 {_esc(who)} 进群" if kind == "invite" else f"✅ 已把 {_esc(who)} 移出群聊")
        text += f"\n{detail}" if detail else ""
        cb_chat = pick.get("chat_id") or getattr(event, "chat_id", None)
        cb_mid = (
            getattr(event, "message_id", None)
            or getattr(event, "msg_id", None)
            or getattr(getattr(event, "original_update", None), "msg_id", None)
        )
        if pick.get("cmd_msg") is not None and isinstance(cb_chat, int):
            await self._delete_cmd_msg(cb_chat, pick["cmd_msg"])
        if pick.get("cmd_msg") is not None and not detail:
            await self._edit_ui_msg(event, text)
            if isinstance(cb_chat, int) and isinstance(cb_mid, int):
                self._schedule_delete_notice(cb_chat, cb_mid, self._cmd_notice_ttl, label=f"/{kind} reply")
        else:
            await self._edit_ui_msg(event, text, [self._back({"room": pick["room"]})])

    async def _ui_clear_ask(self, event, p: dict) -> None:
        await event.answer()
        g = await self.wx.group(p["room"])
        if why := self._not_manager(g):
            await self._edit_ui_msg(event, f"⚠️ {why}", [self._back(p)])
            return
        buttons = [[Button.inline("🧹 确认清空", self._make_ui_token(
            {"action": "gp_clear", "room": p["room"], "key": f"grp-clear-{secrets.token_hex(8)}"})),
            *self._back(p)]]
        await self._edit_ui_msg(event, f"确定要清空 <b>{_esc(p.get('title'))}</b> 的群公告吗？群里所有人都会看到公告被清空。",
                                buttons)

    async def _ui_clear(self, event, p: dict) -> None:
        await event.answer("正在清空…")
        op = await self.wx.clear_group_announcement(p["room"], p.get("key") or f"grp-clear-{secrets.token_hex(8)}")
        status, detail = op_outcome(op)
        if status in ("pending", "review"):
            await self._edit_ui_msg(
                event, f"清空群公告：{_esc(detail)}", self._check_buttons(str(op.get("id") or ""), "清空群公告"))
            return
        note = "🧹 已清空群公告" if status == "ok" else f"⚠️ 清空失败：{_esc(detail)}"
        text, buttons = await self.group_card(p["room"], note=note)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_leave_ask(self, event, p: dict) -> None:
        await event.answer()
        text, buttons = await self._leave_prompt(p["room"], p.get("title") or "")
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_leave(self, event, p: dict) -> None:
        await event.answer("正在退出…")
        op = await self.wx.leave_group(p["room"], p["key"])
        status, detail = op_outcome(op)
        title = p.get("title") or p["room"]
        if status == "ok":
            if self.web_app is not None:
                if hasattr(self.web_app, "mark_group_left"):
                    self.web_app.mark_group_left(p["room"])
                    if hasattr(self.web_app, "_save_group_meta_snapshot") and hasattr(self.web_app, "_directory_identity"):
                        await self.web_app._save_group_meta_snapshot(self.web_app._directory_identity())
                else:
                    self.web_app.invalidate_group(p["room"])
            cb_chat = p.get("chat_id") or getattr(event, "chat_id", None)
            cb_mid = (
                getattr(event, "message_id", None)
                or getattr(event, "msg_id", None)
                or getattr(getattr(event, "original_update", None), "msg_id", None)
            )
            if p.get("cmd_msg") is not None and isinstance(cb_chat, int):
                await self._delete_cmd_msg(cb_chat, p["cmd_msg"])
            noun = self._thread_noun(p["room"])
            buttons = None
            if self._dest_for_thread(p["room"]) is not None:
                buttons = [[Button.inline(f"🔗 同时解除 Telegram {noun}绑定", self._make_ui_token(
                    {"action": "gp_unlink", "room": p["room"], "title": title,
                     **({"chat_id": cb_chat} if isinstance(cb_chat, int) else {})}))]]
            await self._edit_ui_msg(event, f"🚪 已退出微信群 <b>{_esc(title)}</b>，聊天记录保留。", buttons)
            if p.get("cmd_msg") is not None and isinstance(cb_chat, int) and isinstance(cb_mid, int):
                ttl = self._panel_notice_ttl if buttons else self._cmd_notice_ttl
                self._schedule_delete_notice(cb_chat, cb_mid, ttl, label="/leave reply")
        elif status == "failed":
            await self._edit_ui_msg(event, f"⚠️ 退出失败：{_esc(detail)}")
        else:
            await self._edit_ui_msg(
                event, f"退出群聊：{_esc(detail)}", self._check_buttons(str(op.get("id") or ""), "退出群聊"))

    async def _ui_unlink(self, event, p: dict) -> None:
        await event.answer()
        noun = self._thread_noun(p["room"])
        self._unlink_thread(p["room"])
        await self._edit_ui_msg(event, f"🚪 已退出微信群 <b>{_esc(p.get('title'))}</b>，并解除了 Telegram {noun}绑定。")
        cb_chat = p.get("chat_id") or getattr(event, "chat_id", None)
        cb_mid = (
            getattr(event, "message_id", None)
            or getattr(event, "msg_id", None)
            or getattr(getattr(event, "original_update", None), "msg_id", None)
        )
        if isinstance(cb_chat, int) and cb_chat < 0 and isinstance(cb_mid, int):
            self._schedule_delete_notice(cb_chat, cb_mid, self._cmd_notice_ttl, label="/leave unlink reply")

    async def _ui_pin_replace(self, event, p: dict) -> None:
        room = str(p.get("room") or "").strip()
        msg_id = str(p.get("msg_id") or "").strip()
        if not room or not msg_id:
            await event.answer("参数无效", alert=True)
            return
        await event.answer("正在替换置顶…")
        pin = await self.wx.pin_group_message(room, msg_id, replace_earliest=True)
        summary = replace_wx_emojis(str((pin or {}).get("summary") or "").strip())
        short = summary if len(summary) <= 80 else summary[:80] + "…"
        cb_chat = p.get("chat_id") or getattr(event, "chat_id", None)
        cb_mid = (
            getattr(event, "message_id", None)
            or getattr(event, "msg_id", None)
            or getattr(getattr(event, "original_update", None), "msg_id", None)
        )
        if p.get("cmd_msg") is not None and isinstance(cb_chat, int):
            await self._delete_cmd_msg(cb_chat, p["cmd_msg"])
        await self._edit_ui_msg(
            event,
            "📌 已替换最早置顶并置顶该消息" + (f"：{_esc(short)}" if short else ""),
        )
        if p.get("cmd_msg") is not None and isinstance(cb_chat, int) and isinstance(cb_mid, int):
            self._schedule_delete_notice(cb_chat, cb_mid, self._cmd_notice_ttl, label="/pinmsg replace reply")

    async def _ui_unpin(self, event, p: dict) -> None:
        room = str(p.get("room") or "").strip()
        pin_id = p.get("pin_id")
        if not room or not isinstance(pin_id, int) or isinstance(pin_id, bool) or pin_id < 0:
            await event.answer("参数无效", alert=True)
            return
        await event.answer("正在移除置顶…")
        await self.wx.unpin_group_message(room, pin_id)
        text, buttons = await self._group_pins_card(room, note="✅ 已移除该条群置顶")
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_pins_refresh(self, event, p: dict) -> None:
        room = str(p.get("room") or "").strip()
        if not room:
            await event.answer("参数无效", alert=True)
            return
        await event.answer()
        text, buttons = await self._group_pins_card(room)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_check(self, event, p: dict) -> None:
        await event.answer("正在查询…")
        what = p.get("what") or "操作"
        op_id = str(p.get("op_id") or "").strip()
        if not op_id:
            await self._edit_ui_msg(event, f"{_esc(what)}：无法查询该操作记录，请在手机微信上确认结果。")
            return
        try:
            op = await self.wx.operation(op_id)
        except WeChatError as e:
            if e.status == 404:
                await self._edit_ui_msg(event, f"{_esc(what)}：操作记录已过期或已清理，请在手机微信上确认结果。")
                return
            raise
        status, detail = op_outcome(op)
        if status == "ok":
            if room := p.get("forget_room"):
                self._forget_names(room)
            await self._edit_ui_msg(event, f"✅ {_esc(what)}已完成" + (f"\n{detail}" if detail else ""))
            return
        buttons = None if status == "failed" else [[Button.inline("🔄 再次查看", self._make_ui_token(dict(p)))]]
        await self._edit_ui_msg(event, f"{'⚠️ ' if status == 'failed' else ''}{_esc(what)}：{_esc(detail)}", buttons)

    # --- group system notices from `group.updated` snapshots -------------------------
    def _group_snap_owner(self) -> str:
        acc = str(getattr(self.wx, "account", "") or "").strip()
        wxid = str(getattr(self, "_self_wxid", "") or "").strip()
        return f"{acc}:{wxid}" if acc else wxid

    def _load_group_snapshot(self, room: str) -> dict | None:
        raw = self.store.get(f"{_GROUP_SNAP_PREFIX}{room}")
        if not raw:
            return None
        try:
            snap = json.loads(raw)
        except (ValueError, TypeError):
            return None
        if not isinstance(snap, dict):
            return None
        owner = self._group_snap_owner()
        if owner and snap.get("owner") not in ("", owner):
            return None
        return snap

    def _save_group_snapshot(
        self,
        room: str,
        *,
        name: str,
        members: dict[str, str],
        in_group: bool = True,
    ) -> None:
        payload = {
            "owner": self._group_snap_owner(),
            "name": name,
            "members": members,
            "inGroup": bool(in_group),
        }
        try:
            self.store.set(f"{_GROUP_SNAP_PREFIX}{room}", json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        except Exception:
            log.debug("Could not persist group snapshot for %s", room, exc_info=True)

    @staticmethod
    def _members_dict(raw_members: list[dict] | None) -> dict[str, str]:
        out: dict[str, str] = {}
        for m in raw_members or ():
            if not isinstance(m, dict):
                continue
            uid = _member_id(m).strip()
            if uid:
                out[uid] = _label(m)
        return out

    def _record_group_snapshot_if_missing(
        self,
        room: str,
        group: dict | None,
        members: list[dict] | None,
    ) -> bool:
        """Seed a baseline snapshot without extra I/O when a group's roster is already loaded."""
        if not room or not is_group_id(room) or not self.cfg.bridge.group_system_notices:
            return False
        if self._dest_for_thread(room) is None or self._load_group_snapshot(room) is not None:
            return False
        mem_map = self._members_dict(members)
        if not mem_map or len(mem_map) > _GROUP_NOTICE_MAX_MEMBERS:
            return False
        g = group if isinstance(group, dict) else {}
        gname = str(g.get("name") or g.get("displayName") or "").strip()
        if gname == room:
            gname = ""
        self._save_group_snapshot(room, name=gname, members=mem_map, in_group=(g.get("isInGroup") is not False))
        return True

    async def on_wx_group_updated(self, data: dict, *, event_created_at: str | None = None) -> None:
        """Sync Telegram title/cache and emit silent group system notices on member/name changes."""
        gid = str(data.get("groupId") or "").strip()
        if not gid:
            if self.web_app is not None:
                self.web_app.invalidate_group(None, keep_meta=True)
            return
        await self.on_wx_profile_changed(gid, raise_transient=True)
        if not self.cfg.bridge.group_system_notices or not self.wx_ready or not is_group_id(gid):
            return
        dest = self._dest_for_thread(gid)
        if dest is None:
            return

        source = str(data.get("source") or "").strip()
        origin = str(data.get("origin") or "").strip()
        silent_only = (
            source in _GROUP_NOTICE_SILENT_SOURCES
            or origin in _GROUP_NOTICE_SILENT_ORIGINS
        )
        if not silent_only and origin == "catchup":
            if not self._is_new({}, origin, event_created_at=event_created_at):
                silent_only = True

        try:
            g = await self.wx.group(gid)
        except WeChatError as e:
            if e.code in ("not_found", "group_contact_unavailable"):
                g = {"id": gid, "isInGroup": False}
            else:
                log.debug("Skipping group.updated diff for %s: %s", gid, e.code)
                return
        if not isinstance(g, dict):
            return

        prev = self._load_group_snapshot(gid)
        prev_name = str(prev.get("name") or "").strip() if isinstance(prev, dict) else ""
        prev_members = dict(prev.get("members") or {}) if isinstance(prev, dict) else {}
        in_group = g.get("isInGroup") is not False

        if not in_group:
            if isinstance(prev, dict) and prev.get("inGroup", True) and not silent_only:
                chat_id, topic_id = dest
                try:
                    await self.bot.send_message(
                        chat_id, "<i>🚪 已退出该群聊</i>", parse_mode="html",
                        silent=True, reply_to=topic_id, link_preview=False,
                    )
                except Exception as e:
                    from .outbox import is_transient_tg_error
                    if is_transient_tg_error(e):
                        raise
                    log.debug("Could not send left-group notice for %s: %s", gid, e)
            self._save_group_snapshot(gid, name=prev_name, members=prev_members, in_group=False)
            if self.web_app is not None and hasattr(self.web_app, "mark_group_left"):
                self.web_app.mark_group_left(gid)
                if hasattr(self.web_app, "_save_group_meta_snapshot") and hasattr(self.web_app, "_directory_identity"):
                    await self.web_app._save_group_meta_snapshot(self.web_app._directory_identity())
            return

        new_name = str(g.get("name") or g.get("displayName") or "").strip()
        if new_name == gid:
            new_name = ""

        lines: list[str] = []
        if prev is not None and not silent_only and prev_name and new_name and new_name != prev_name:
            lines.append(f"<i>📝 群名称已修改为「{_esc(replace_wx_emojis(new_name))}」</i>")

        members_refreshed = data.get("membersRefreshed")
        want_members = (
            prev is None
            or not prev_members
            or members_refreshed is True
            or (members_refreshed is None and source in ("remote_sync", "remote_sync_refresh", "native_mutation"))
        )
        mcount = g.get("memberCount")
        if isinstance(mcount, int) and mcount > _GROUP_NOTICE_MAX_MEMBERS:
            want_members = False

        next_members = prev_members
        if want_members:
            try:
                raw_members = await self.wx.group_members(gid)
            except WeChatError as e:
                log.debug("Could not fetch members for group.updated diff of %s: %s", gid, e.code)
                raw_members = []
            cur_members = self._members_dict(raw_members)
            if cur_members and len(cur_members) <= _GROUP_NOTICE_MAX_MEMBERS:
                next_members = cur_members
                if prev is not None and prev_members and not silent_only:
                    self_id = str(getattr(self, "_self_wxid", "") or "").strip()
                    joined = [uid for uid in cur_members if uid not in prev_members and uid != self_id]
                    left = [uid for uid in prev_members if uid not in cur_members and uid != self_id]
                    if joined:
                        names_s = _format_member_names(joined, cur_members)
                        lines.append(f"<i>👥 {_esc(replace_wx_emojis(names_s))} 加入了群聊</i>")
                    if left:
                        names_s = _format_member_names(left, prev_members)
                        lines.append(f"<i>👥 {_esc(replace_wx_emojis(names_s))} 离开了群聊</i>")

        if lines:
            chat_id, topic_id = dest
            try:
                await self.bot.send_message(
                    chat_id, "\n".join(lines), parse_mode="html",
                    silent=True, reply_to=topic_id, link_preview=False,
                )
            except Exception as e:
                from .outbox import is_transient_tg_error
                if is_transient_tg_error(e):
                    raise
                log.debug("Could not send group system notice for %s: %s", gid, e)

        self._save_group_snapshot(gid, name=new_name or prev_name, members=next_members, in_group=True)

    async def seed_group_snapshots(self) -> int:
        """Silently build baseline snapshots for bridged groups that do not have one yet."""
        if not self.cfg.bridge.group_system_notices or not self.wx_ready:
            return 0
        rooms: list[str] = []
        seen: set[str] = set()
        for wx_id, _, _, _ in self.store.list_threads():
            if is_group_id(wx_id) and wx_id not in seen:
                seen.add(wx_id)
                rooms.append(wx_id)
        for wx_id, _, _, _ in self.store.list_topic_groups():
            if is_group_id(wx_id) and wx_id not in seen:
                seen.add(wx_id)
                rooms.append(wx_id)
        for fc in self._active_forums():
            for wx_id, _, _, _ in self.store.list_topics(fc):
                if is_group_id(wx_id) and wx_id not in seen:
                    seen.add(wx_id)
                    rooms.append(wx_id)
        targets = [r for r in rooms if self._load_group_snapshot(r) is None]
        if not targets:
            return 0

        sem = asyncio.Semaphore(2)
        seeded = 0

        async def _seed_one(room: str) -> bool:
            async with sem:
                if not self.wx_ready:
                    return False
                try:
                    g = await self.wx.group(room)
                except WeChatError:
                    return False
                if not isinstance(g, dict) or g.get("isInGroup") is False:
                    return False
                mcount = g.get("memberCount")
                if isinstance(mcount, int) and mcount > _GROUP_NOTICE_MAX_MEMBERS:
                    return False
                try:
                    raw_members = await self.wx.group_members(room)
                except WeChatError:
                    return False
                mem_map = self._members_dict(raw_members)
                if not mem_map or len(mem_map) > _GROUP_NOTICE_MAX_MEMBERS:
                    return False
                gname = str(g.get("name") or g.get("displayName") or "").strip()
                if gname == room:
                    gname = ""
                self._save_group_snapshot(room, name=gname, members=mem_map, in_group=True)
                return True

        for i in range(0, len(targets), 10):
            batch = targets[i : i + 10]
            results = await asyncio.gather(*(_seed_one(r) for r in batch))
            seeded += sum(1 for ok in results if ok)
            if i + 10 < len(targets):
                await asyncio.sleep(0.05)
        return seeded
