"""WeChat friend requests and contact settings, shown as Telegram cards with buttons."""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import secrets
import time
from datetime import datetime

from telethon import Button, errors, functions, types, utils

from . import cards
from .botapi import BotApiFileTooBigError
from .formatting import (
    MEDIA_REASONS,
    TG_CAPTION_LIMIT,
    TG_TEXT_LIMIT,
    _chunks,
    _dead_chat,
    _fingerprint,
    _is_official_account,
    _is_openim,
    _normalize_wx_text,
    _tg_msg_fingerprint,
    _topic_gone,
    contact_card_caption_tail,
    format_wx_summary,
)
from .wechat import _CHINA_TZ, CONTACT_CARD_TYPES, OP_OK, SEND_OK, Media, WeChatError, is_group_id

log = logging.getLogger("contacts")

PRIVACY_FIELDS = ("chatsOnly", "hideMyPosts", "hideTheirPosts")
# Moments toggles (privacy field, button label); WeChat hides them while the friend is chats-only
MOMENT_FLAGS = (("hideMyPosts", "不让 TA 看我"), ("hideTheirPosts", "不看 TA"))
CHATS_ONLY = {"chatsOnly": True, "hideMyPosts": False, "hideTheirPosts": False}
NAME_SYNC_ROUNDS = 15  # /syncnames: a round pulls at most 10 pages or runs 2 minutes, then resumes

CONTACT_ERRORS = {
    "stale_contact_request": "这条请求刚刚有了变化，请重新查看",
    "contact_request_not_actionable": "这条请求已经无法通过（可能已过期，或你们已经是好友）",
    "stale_contact_privacy": "权限刚在别处改过，已刷新，请重试",
    "contact_privacy_unresolved": "暂时读不到和 TA 的权限设置",
    "contact_privacy_pending": "上一次权限修改还在处理中，请稍后再试",
    "contact_privacy_partial": "只有部分权限改成功了，请刷新后确认",
    "contact_flags_unresolved": "暂时无法确认和 TA 的好友关系",
    "forbidden": "daemon 令牌没有 admin 权限，不能修改（请给桥接用的令牌加上 admin 范围）",
    "insufficient_scope": "daemon 令牌没有 admin 权限，不能修改（请给桥接用的令牌加上 admin 范围）",
    "ordinary_contact_required": "这类联系人不支持设置朋友圈权限",
    "profile_identity_unavailable": "微信账号资料暂时不可读，请稍后再试",
    "stale_recipient_reference": "搜索结果已过期，请重新发送 /add",
    "invalid_recipient_reference": "搜索结果已过期，请重新发送 /add",
    "contact_discovery_rejected": "微信没有找到这个用户（或对方不允许通过微信号搜到自己）",
    "invalid_contact_input": "输入格式不对（太长或含有特殊字符）",
    "contact_operation_interrupted": "操作被中断，请在手机微信上确认结果",
    "needs_review": "结果未知，请在手机微信上确认，不要重复操作",
    "not_found": "找不到这条记录",
    "profile_unavailable": "微信资料暂时不可读，请稍后再试",
    "auth_required": "微信未登录",
    "idempotency_key_expired": "操作已过期，请重新操作",
    "operation_expired": "操作已过期，请重新操作",
    "invalid_contact_card_request": "名片发送参数无效",
    "unsupported_contact_card_target": "暂不支持发送该类型联系人的名片（仅支持微信好友、公众号或本人）",
    "contact_not_found": "找不到该微信联系人",
    # agent-wechat v4.0.0: fine-grained 503/409 session & shutdown codes
    "service_stopping": "agent-wechat 服务正在停止或重启，请稍后再试",
    "session_superseded": "微信登录会话已更新，请稍后再试",
    "push_session_superseded": "微信连接状态已更新，请稍后再试",
    "authorization_generation_changed": "微信登录状态已变更，请重试",
    # agent-wechat v4.1.0: contact label codes
    "contact_label_id_invalid": "联系人标签 ID 无效",
    "contact_label_id_repeated": "联系人标签列表包含重复项",
    "contact_label_name_empty": "标签名称不能为空",
    "contact_label_name_invalid_character": "标签名称包含不允许的字符",
    "contact_label_name_taken": "已存在同名联系人标签",
    "contact_label_name_too_long": "标签名称过长",
    "contact_label_not_found": "找不到该联系人标签",
    # agent-wechat v4.2.0: WeCom (@openim) contact codes
    "wecom_labels_unsupported": "企业微信联系人不支持设置标签",
    "wecom_privacy_unsupported": "企业微信联系人不支持该朋友权限设置",
    "wecom_context_required": "查找该企业微信联系人需要所在群上下文",
    "wecom_contact_required": "指定群聊上下文时仅支持查找企业微信联系人",
    # agent-wechat v4.3.0: thread folding codes
    "ordinary_thread_required": "只支持普通微信联系人或群",
    "thread_session_unavailable": "这个会话暂时不可用，请稍后再试",
    "fold_requires_mute": "需要先开启「消息免打扰」，才能折叠该聊天",
    "thread_folding_unavailable": "当前会话或当前 agent-wechat 版本不支持折叠聊天",
    "wecom_unpin_rejected": "微信已接受折叠，但取消置顶被拒绝；同步完成后聊天仍会处于折叠状态，请稍后刷新确认",
    # agent-wechat v4.4.0: profile busy & unreadable contact records
    "profile_busy": "微信资料正在同步写入，请稍后重试",
    "unreadable_contact_records": "部分联系人记录暂时无法解析，可稍后再试",
    "contact_record_unreadable": "部分联系人记录当前版本无法解析",
}

_CARD_SYSTEM_IDS = {
    "filehelper", "fmessage", "medianote", "floatbottle",
    "qmessage", "tmessage", "newsapp", "weibo", "qqmail", "weixin",
    "@placeholder_foldgroup",
}

RELATIONS = {"friend": "✅ 微信好友", "non_contact": "⚠️ 不是微信好友", "unknown": "❔ 好友关系未知"}
_CONTACT_OPEN_PROMPT = "点击下方按钮在 Mini App 中打开"

CONTACT_SOURCE_LABELS = {
    "qq_id": "通过 QQ 号添加",
    "wechat_id_search": "通过搜索微信号添加",
    "friend_verification": "通过好友验证添加",
    "phone_contacts": "通过手机通讯录添加",
    "group_chat": "通过群聊添加",
    "phone_number_search": "通过搜索手机号添加",
    "contact_card": "通过名片分享添加",
    "people_nearby": "通过附近的人添加",
    "qr_code": "通过扫一扫添加",
    "facebook": "通过 Facebook 添加",
}


def _esc(s) -> str:
    return html.escape(str(s or ""), quote=False)


def friendly(code: str | None) -> str:
    code = str(code or "unknown")
    return CONTACT_ERRORS.get(code, code)


def op_error(op: dict) -> str:
    """Why a finished contact operation did not succeed, in words."""
    state = op.get("state") or "unknown"
    if state == "needs_review":
        return CONTACT_ERRORS["needs_review"]
    result = op.get("result") if isinstance(op.get("result"), dict) else {}
    err = op.get("error") if isinstance(op.get("error"), dict) else {}
    return friendly(result.get("code") or op.get("reason") or err.get("code") or state)


def ago(ts) -> str:
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    secs = max(0, int(time.time()) - ts)
    if secs < 60:
        return "刚刚"
    if secs < 3600:
        return f"{secs // 60} 分钟前"
    if secs < 86400:
        return f"{secs // 3600} 小时前"
    if secs < 30 * 86400:
        return f"{secs // 86400} 天前"
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def one_line(text, limit: int = 200) -> str:
    text = " ".join(str(text or "").split())
    return text[:limit] + "…" if len(text) > limit else text


def format_contact_region(contact: dict | None, fallback: str = "") -> str:
    """Format a contact's region from v4.2.0 `ContactRegion` dict or legacy string fields."""
    if isinstance(contact, dict):
        raw_reg = contact.get("region")
        if isinstance(raw_reg, dict):
            country = " ".join(str(raw_reg.get("country") or "").split())
            province = " ".join(str(raw_reg.get("province") or "").split())
            city = " ".join(str(raw_reg.get("city") or "").split())
            parts: list[str] = []
            # Omit redundant "CN" prefix when domestic province/city is present
            if country and (not (province or city) or country.upper() != "CN"):
                parts.append(country)
            for p in (province, city):
                if p and all(p.casefold() != x.casefold() for x in parts):
                    parts.append(p)
            if parts:
                return " ".join(parts)
        elif isinstance(raw_reg, str):
            reg = " ".join(raw_reg.split())
            if reg:
                return reg
        parts = []
        for k in ("province", "city"):
            p = " ".join(str(contact.get(k) or "").split())
            if p and all(p.casefold() != x.casefold() for x in parts):
                parts.append(p)
        if parts:
            return " ".join(parts)
        country = " ".join(str(contact.get("country") or "").split())
        if country:
            return country
    return " ".join(str(fallback or "").split())


def format_contact_source(contact: dict | None) -> str:
    """Format v4.2.0 `contact.source` (`{"code": int, "kind": str | None}`) as a Chinese label."""
    if not isinstance(contact, dict):
        return ""
    src = contact.get("source")
    if isinstance(src, dict):
        kind = str(src.get("kind") or "").strip()
        if kind:
            return CONTACT_SOURCE_LABELS.get(kind, "")
    return ""


def format_contact_added_at(contact: dict | None) -> str:
    """Format v4.2.0 `contact.addedAt` (RFC 3339) in Asia/Shanghai date format (`YYYY-MM-DD`)."""
    if not isinstance(contact, dict):
        return ""
    raw = str(contact.get("addedAt") or "").strip()
    if not raw:
        return ""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(_CHINA_TZ)
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return ""


def extract_wecom_profile(contact: dict | None) -> dict | None:
    """Extract v4.2.0 WeCom (`classification.openIm`) company, customInfo lines, and channelsUsername."""
    if not isinstance(contact, dict):
        return None
    cls = contact.get("classification")
    oi = cls.get("openIm") if isinstance(cls, dict) else None
    company = ""
    custom_info: list[dict] = []
    channels_username = ""

    if isinstance(oi, dict):
        for k in ("companyName", "corpName", "shortName", "descWording"):
            v = str(oi.get(k) or "").strip()
            if v:
                company = v
                break
        if not company and isinstance(oi.get("wordings"), list):
            for w in oi["wordings"]:
                if isinstance(w, dict) and (txt := str(w.get("text") or "").strip()):
                    company = txt
                    break
        channels_username = str(oi.get("channelsUsername") or "").strip()
        if isinstance(oi.get("customInfo"), list):
            for item in oi["customInfo"]:
                if not isinstance(item, dict):
                    continue
                title = " ".join(str(item.get("title") or "").split())
                text = " ".join(str(item.get("text") or "").split())
                if not title and not text:
                    continue
                act = item.get("action") if isinstance(item.get("action"), dict) else {}
                raw_url = str(act.get("url") or "").strip()
                safe_url = raw_url if raw_url.startswith(("http://", "https://")) else ""
                custom_info.append({
                    "title": title,
                    "text": text,
                    "url": safe_url,
                    "tel": str(act.get("tel") or "").strip(),
                    "mailTo": str(act.get("mailTo") or "").strip(),
                })
    if not company:
        for k in ("companyName", "corpName", "openImCompany"):
            v = str(contact.get(k) or "").strip()
            if v:
                company = v
                break

    if not (company or custom_info or channels_username):
        return None
    return {
        "company": company,
        "customInfo": custom_info,
        "channelsUsername": channels_username,
    }


def _digest(*parts) -> str:
    """Stable idempotency-key part: the same press on the same request version is one operation."""
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:24]


class ContactsMixin:
    """Friend-request notifications, /requests, /add and the /contact card. Mixed into Bridge."""

    # --- events ---------------------------------------------------------------
    async def on_friend_request_event(self, data: dict) -> None:
        # Our own accept/delete/send also logs an event (with operationId); the card already shows it.
        if not self.cfg.bridge.friend_requests or data.get("operationId"):
            return
        rid = data.get("requestId")
        if not rid:
            return
        try:
            req = await self.wx.contact_request(str(rid))
        except WeChatError as e:
            log.info("Could not read friend request %s: %s", rid, e.code)
            return
        if req.get("direction") != "incoming" or not req.get("actionable") or req.get("state") == "contact":
            return
        if data.get("source") == "contact_sync" and not req.get("attention"):
            return  # an old request found while syncing contacts, already handled on the phone
        key = f"friend_request:{rid}"
        version = str(req.get("version") or "")
        if self.store.get(key) == version:
            return
        text, buttons = self._request_card(req, new=True)
        if await self.notify(text, parse_mode="html", buttons=buttons, link_preview=False) is not None:
            self.store.set(key, version)

    async def on_wx_profile_changed(self, wx_id: str | None, *, asked: bool = False) -> bool:
        """A contact's remark/nickname or a group's name changed in WeChat: follow it in Telegram.
        asked: the owner made this change here (/remark), so follow it even right after a /syncnames.
        True when a Telegram title was changed."""
        if not wx_id:
            return False
        self._forget_names(wx_id)
        if (wa := getattr(self, "web_app", None)) is not None:
            if is_group_id(wx_id):
                wa.invalidate_group(wx_id)
            else:
                wa.invalidate_contact(wx_id)
        if not self.cfg.bridge.auto_rename:
            return False
        if not asked and not is_group_id(wx_id) and (
                self._names_syncing or time.monotonic() < self._names_quiet_until):
            return False  # a /syncnames reports every contact as updated: renaming them all hits flood limits
        dest = self._dest_for_thread(wx_id)
        if dest is None or await self._outdated_title(wx_id) is None:
            return False
        title, status = await self.sync_title(dest[0], wx_id)
        if status and status != "unchanged":
            log.info("Could not follow the WeChat name of %s: %s", wx_id, status)
            return False
        log.info("Renamed the Telegram %s of %s to %r", "topic" if dest[1] is not None else "group", wx_id, title)
        return status == ""

    async def _outdated_title(self, wx_id: str) -> str | None:
        """The title the bridged chat of wx_id should have, when it differs from the current one."""
        try:
            thread = await self.wx.thread(wx_id)
        except WeChatError:
            if is_group_id(wx_id):
                return None
            try:
                contact = await self.wx.contact(wx_id)
            except WeChatError:
                return None
            thread = {"id": wx_id, "kind": "direct", "displayName": contact.get("displayName")}
        thread = await self._named_thread(thread)
        if not thread.get("displayName"):
            return None
        title = self._title(thread)
        return None if title == self._link_title(wx_id) else title

    # --- remarks: /remark in a chat, /syncnames in private ----------------------------
    async def cmd_remark(
        self, chat_id: int, reply_to: int | None, wx_id: str, arg: str,
        *, cmd_msg_id: int | None = None,
    ) -> None:
        async def say(text: str, buttons=None) -> None:
            await self.bot.send_message(
                chat_id, text, parse_mode="html", buttons=buttons, reply_to=reply_to, link_preview=False,
            )

        async def say_done(text: str) -> None:
            await self._reply_and_cleanup_cmd(
                chat_id, wx_id, cmd_msg_id, text,
                parse_mode="html", link_preview=False, label="/remark reply",
            )

        if not self.wx_ready:
            return await say("🔐 微信尚未登录，登录后再改备注。")
        arg = arg.strip()
        if not arg and (wa := getattr(self, "web_app", None)) is not None:
            if is_group_id(wx_id):
                wa.maybe_prewarm_group(wx_id)
                await self._reply_and_cleanup_cmd(
                    chat_id, wx_id, cmd_msg_id, _CONTACT_OPEN_PROMPT,
                    parse_mode="html", buttons=[[Button.url("群聊管理", wa.group_link(wx_id))]],
                    link_preview=False, delay=self._panel_notice_ttl, label="/remark miniapp",
                )
                return
            wa.maybe_prewarm_contact(wx_id)
            await self._reply_and_cleanup_cmd(
                chat_id, wx_id, cmd_msg_id, _CONTACT_OPEN_PROMPT,
                parse_mode="html", buttons=[[Button.url("好友资料", wa.contact_link(wx_id))]],
                link_preview=False, delay=self._panel_notice_ttl, label="/remark miniapp",
            )
            return
        if is_group_id(wx_id):
            await self._cmd_group_remark(say, wx_id, arg, say_done=say_done)
            return
        try:
            contact = await self.wx.contact(wx_id)
        except WeChatError as e:
            return await say(f"⚠️ 读取联系人资料失败：{_esc(friendly(e.code))}")
        current = str(contact.get("remark") or "")
        if not arg:
            now = f"当前备注：<b>{_esc(current)}</b>" if current else "当前没有备注"
            return await say(f"{now}\n\n发送 <code>/remark 新备注</code> 修改，<code>/remark -</code> 清除。")
        remark = None if arg in ("-", "－") else arg
        if (remark or "") == current:
            return await say_done("备注没有变化。")
        key = f"ct-remark-{secrets.token_hex(8)}"
        for attempt in range(2):
            version = str(contact.get("privacyVersion") or "")
            if not version:
                why = contact.get("privacyUnavailable")
                return await say("⚠️ 暂时不能改这个联系人的备注：" + _esc(friendly(why) if why else "读不到资料版本"))
            try:
                op = await self.wx.set_contact_remark(wx_id, remark, version, key)
                break
            except WeChatError as e:
                if e.code != "stale_contact_privacy" or attempt:
                    return await say(f"⚠️ 修改备注失败：{_esc(friendly(e.code))}")
                # Changed elsewhere since we read it: read the new version and try once more
                key = f"ct-remark-{secrets.token_hex(8)}"
                try:
                    contact = await self.wx.contact(wx_id)
                except WeChatError as e2:
                    return await say(f"⚠️ 修改备注失败：{_esc(friendly(e2.code))}")
        if op.get("state") not in OP_OK:
            return await say(f"⚠️ 修改备注失败：{_esc(op_error(op))}")
        self._forget_names(wx_id)
        noun = self._thread_noun(wx_id)
        done = f"已把备注改为 <b>{_esc(remark)}</b>" if remark else "已清除备注"
        follow = f"，{noun}标题会跟着更新" if self.cfg.bridge.auto_rename else ""
        await say_done(f"✅ {done}。几秒后同步到手机微信{follow}。")
        # The daemon also reports the change as contact.updated (v4.4.0+; contacts.updated on older daemons);
        # following it here as well covers a missed event
        await self._await_remark(wx_id, remark)
        await self.on_wx_profile_changed(wx_id, asked=True)

    async def _await_remark(self, wx_id: str, remark: str | None, wait: float = 10.0) -> None:
        """Wait (briefly) until the daemon reports the new remark as saved."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while True:
            try:
                c = await self.wx.contact(wx_id)
                if not c.get("remarkPending") and (c.get("remark") or None) == remark:
                    return
            except WeChatError:
                pass
            if loop.time() >= deadline:
                return
            await asyncio.sleep(self._remark_poll)

    async def cmd_sync_names(self, event) -> None:
        """Pull the whole contact catalog from WeChat again (remarks missing from old profiles come back).
        Only the contact data is refreshed: Telegram titles are left alone (renaming many chats at once
        runs into Telegram's flood limits); the chats whose title is now outdated are listed for /rename."""
        if self._names_syncing:
            await event.reply("⏳ 已经在同步了，请稍候。")
            return
        self._names_syncing = True
        try:
            await event.reply("⏳ 正在从微信重新同步联系人资料（含备注），好友多时需要几分钟…")
            result: dict = {}
            for _ in range(NAME_SYNC_ROUNDS):
                try:
                    op = await self.wx.sync_contacts()
                except WeChatError as e:
                    await event.reply(f"⚠️ 同步失败：{_esc(friendly(e.code))}", parse_mode="html")
                    return
                if op.get("state") not in OP_OK:
                    await event.reply(f"⚠️ 同步没有完成：{_esc(op_error(op))}", parse_mode="html")
                    return
                result = op.get("result") if isinstance(op.get("result"), dict) else {}
                if result.get("complete") or not result.get("resumeAvailable"):
                    break  # otherwise: a round stops after 10 pages or 2 minutes; the next one resumes
            self._contact_name_cache.clear()
            self.names.clear()
            outdated: list[tuple[str, str]] = []
            for wx_id, _, _ in self._link_rows():
                if not is_group_id(wx_id) and (title := await self._outdated_title(wx_id)):
                    outdated.append((self._link_title(wx_id) or wx_id, title))
            has_standalone = self.topics and any(
                not self._is_forum_chat(c) for _, c, _, _ in self.store.list_topic_groups()
            )
            noun = "群/话题" if has_standalone else ("话题" if self.topics else "群")
            lines = ["✅ 联系人资料已从微信重新同步。" if result.get("complete") or not result.get("resumeAvailable")
                     else "⚠️ 同步了一部分，还没完成，稍后再发一次 <code>/syncnames</code> 会接着同步。"]
            failed = result.get("failedItems")
            failed = len(failed) if isinstance(failed, (list, dict)) else failed if isinstance(failed, int) else 0
            unreadable = result.get("unreadableCount")
            unreadable = (
                unreadable
                if isinstance(unreadable, int) and not isinstance(unreadable, bool) and unreadable > 0
                else 0
            )
            if failed:
                if unreadable and unreadable >= failed:
                    lines.append(f"有 {unreadable} 个联系人记录当前版本暂时无法解析，可以稍后再试。")
                elif unreadable:
                    lines.append(f"有 {failed} 个联系人这次没拉到（其中 {unreadable} 个记录暂时无法解析），可以稍后再试。")
                else:
                    lines.append(f"有 {failed} 个联系人这次没拉到，可以稍后再试。")
            if not outdated:
                lines.append(f"{noun}标题都已是最新。")
            else:
                lines += ["", f"为避免触发 Telegram 频率限制，没有自动改{noun}标题。"
                              f"以下 {len(outdated)} 个{noun}的标题与微信不一致，需要时在对应{noun}里发 <code>/rename</code>："]
                lines += [f"• {_esc(old)} → <b>{_esc(new)}</b>" for old, new in outdated[:30]]
                if len(outdated) > 30:
                    lines.append(f"……还有 {len(outdated) - 30} 个")
            await event.reply("\n".join(lines), parse_mode="html")
        finally:
            self._names_syncing = False
            # the daemon's contact.updated events for this sync may still be on their way
            self._names_quiet_until = time.monotonic() + 120

    # --- friend request cards ---------------------------------------------------
    def _request_card(self, req: dict, *, new: bool = False, note: str = "") -> tuple[str, list | None]:
        name = req.get("displayName") or req.get("peerId") or "?"
        peer = req.get("peerId") or ""
        incoming = req.get("direction") == "incoming"
        state = req.get("state")
        if state == "contact":
            head = "🤝 <b>已经是微信好友</b>"
        elif incoming:
            head = "👋 <b>新的微信好友请求</b>" if new else "👋 <b>微信好友请求</b>"
        else:
            head = "📨 <b>已发出的好友请求</b>"
        lines = [head, "", f"<b>{_esc(name)}</b>"]
        if peer and peer != name:
            lines.append(f"微信号：<code>{_esc(peer)}</code>")
        msg = one_line(req.get("message"))
        if msg:
            lines.append(f"💬 「{_esc(msg)}」")
        if when := ago(req.get("updatedAt")):
            lines.append(f"🕘 {when}")
        older = [h for h in (req.get("history") or [])
                 if isinstance(h, dict) and one_line(h.get("message")) and one_line(h.get("message")) != msg]
        older = sorted(older, key=lambda h: h.get("createdAt") or 0)[-3:]
        if older:
            lines += ["", "<b>更早的验证消息</b>"]
            for h in older:
                who = "TA" if h.get("direction") == "incoming" else "我"
                when = ago(h.get("createdAt"))
                lines.append(f"• {who}：{_esc(one_line(h.get('message'), 80))}" + (f"（{when}）" if when else ""))
        if note:
            lines += ["", note]
        buttons = None
        if incoming and req.get("actionable") and state != "contact":
            base = {"rid": req.get("id"), "name": name, "peer": peer}

            def tok(action: str, **kw) -> bytes:
                return self._make_ui_token({"action": action, **base, **kw})

            buttons = [
                [Button.inline("✅ 通过", tok("fr_accept", mode="plain")),
                 Button.inline("💬 通过并聊天", tok("fr_accept", mode="chat"))],
            ]
            if _is_openim(peer):
                buttons.append([Button.inline("🗑 删除记录", tok("fr_delete"))])
            else:
                buttons.append([
                    Button.inline("🔒 通过（仅聊天）", tok("fr_accept", mode="chats_only")),
                    Button.inline("🗑 删除记录", tok("fr_delete")),
                ])
        return "\n".join(lines), buttons

    async def _open_chat_button(
        self,
        wx_id: str,
        name: str,
        *,
        kind: str = "direct",
        preserve_text: bool = False,
    ) -> list:
        has_dest = self._dest_for_thread(wx_id) is not None
        if has_dest:
            if jump := await self._chat_jump_url(wx_id):
                return [Button.url("💬 打开聊天", jump)]
            label = "💬 打开聊天"
        else:
            noun = self._thread_noun(wx_id)
            label = f"💬 发起聊天（建{noun}）"
        payload: dict = {"action": "open_wx", "wx_id": wx_id, "name": name, "kind": kind}
        if preserve_text:
            payload["preserve_text"] = True
        return [Button.inline(label, self._make_ui_token(payload))]

    async def cmd_requests(self, event) -> None:
        if (wa := getattr(self, "web_app", None)) is not None:
            wa.maybe_prewarm_directory()
            await event.reply(
                _CONTACT_OPEN_PROMPT,
                parse_mode="html",
                buttons=[[Button.url("新的朋友", wa.directory_link(tab="requests"))]],
                link_preview=False,
            )
            return
        page = await self.wx.contact_requests(direction="incoming", actionable=True, limit=10)
        items = page.get("items") or []
        total = max(int(page.get("pendingIncomingCount") or 0), len(items))
        if len(items) == 1:
            text, buttons = self._request_card(items[0])
            await event.reply(text, parse_mode="html", buttons=buttons, link_preview=False)
            return
        if not items:
            lines = ["✅ 没有待处理的微信好友请求。"]
            try:
                sent = (await self.wx.contact_requests(direction="outgoing", limit=10)).get("items") or []
            except WeChatError:
                sent = []
            sent = [r for r in sent if r.get("state") == "request_sent"][:5]
            if sent:
                lines += ["", "<b>等待对方通过</b>"]
                for r in sent:
                    when = ago(r.get("updatedAt"))
                    lines.append(f"• {_esc(r.get('displayName') or r.get('peerId'))}" + (f" · {when}" if when else ""))
            lines += ["", "💡 发送 <code>/add 微信号 验证消息</code> 添加好友。"]
            await event.reply("\n".join(lines), parse_mode="html")
            return
        lines = [f"👋 <b>待处理的微信好友请求（{total}）</b>", ""]
        buttons = []
        for i, r in enumerate(items, 1):
            name = r.get("displayName") or r.get("peerId") or "?"
            msg = one_line(r.get("message"), 40)
            when = ago(r.get("updatedAt"))
            lines.append(f"{i}. <b>{_esc(name)}</b>" + (f" — 「{_esc(msg)}」" if msg else "")
                         + (f" · {when}" if when else ""))
            buttons.append([Button.inline(f"👤 {i}. {name[:24]}", self._make_ui_token(
                {"action": "fr_view", "rid": r.get("id"), "name": name}))])
        if total > len(items):
            lines.append(f"\n（只显示最近 {len(items)} 条）")
        lines.append("\n点下方名字查看详情并通过。")
        await event.reply("\n".join(lines), parse_mode="html", buttons=buttons)

    # --- adding friends -----------------------------------------------------------
    async def _discover_contact_with_context(self, query: str, *, group_id: str | None = None) -> dict:
        """Discover a WeChat or WeCom contact; retries with remembered `@chatroom` context on `wecom_context_required`."""
        try:
            return await self.wx.discover_contact(query, group_id=group_id)
        except WeChatError as e:
            if e.code != "wecom_context_required" or group_id or not _is_openim(query):
                raise
            candidates: list[str] = []
            seen: set[str] = set()

            def _add_room(rid: str | None) -> None:
                r = str(rid or "").strip()
                if r and r.endswith("@chatroom") and r not in seen:
                    seen.add(r)
                    candidates.append(r)

            if (wa := getattr(self, "web_app", None)) is not None:
                for rid in getattr(wa, "_openim_rooms", {}).get(query, ()):
                    _add_room(rid)
            for tid, uid in list(getattr(self, "names", {}).keys()):
                if uid == query:
                    _add_room(tid)
            if not candidates:
                raise
            last_err: WeChatError = e
            for rid in candidates[:3]:
                try:
                    return await self.wx.discover_contact(query, group_id=rid)
                except WeChatError as e2:
                    last_err = e2
            raise last_err

    async def cmd_add(self, event, arg: str) -> None:
        query, _, greeting = arg.strip().partition(" ")
        greeting = greeting.strip()
        if not query:
            if (wa := getattr(self, "web_app", None)) is not None:
                wa.maybe_prewarm_directory()
                await event.reply(
                    _CONTACT_OPEN_PROMPT,
                    parse_mode="html",
                    buttons=[[Button.url("添加朋友", wa.directory_link(tab="add"))]],
                    link_preview=False,
                )
                return
            await event.reply(
                "➕ <b>添加微信好友</b>\n\n用法：<code>/add 微信号 [验证消息]</code>\n"
                "例如 <code>/add wxid_abc123 你好，我是小王</code>\n\n"
                "需要对方准确的微信号；我会先搜索并预览，确认后再发送。",
                parse_mode="html")
            return
        try:
            res = await self._discover_contact_with_context(query)
        except WeChatError as e:
            await event.reply(f"⚠️ 搜索 <code>{_esc(query)}</code> 失败：{_esc(friendly(e.code))}", parse_mode="html")
            return
        text, buttons = await self._discovery_card(query, greeting, res)
        await event.reply(text, parse_mode="html", buttons=buttons, link_preview=False)

    async def _discovery_card(self, query: str, greeting: str, res: dict) -> tuple[str, list | None]:
        req = res.get("request") if isinstance(res.get("request"), dict) else None
        is_wecom = (
            res.get("source") == "wecom"
            or _is_openim(query)
            or _is_openim((req or {}).get("peerId"))
            or _is_openim(res.get("contactId"))
        )
        if contact_id := res.get("contactId"):
            already = "企业微信联系人" if is_wecom else "微信好友"
            return (f"🤝 <code>{_esc(query)}</code> 已经是你的{already}了。",
                    [await self._open_chat_button(contact_id, (req or {}).get("displayName") or query)])
        if req and req.get("direction") == "incoming" and req.get("actionable"):
            return self._request_card(req, note="💡 对方已经向你发过好友请求，直接通过即可。")
        headline = "➕ <b>添加企业微信联系人</b>" if is_wecom else "➕ <b>添加微信好友</b>"
        lines = [headline, "", f"微信号：<code>{_esc(query)}</code>"]
        if req and req.get("state") == "request_sent":
            when = ago(req.get("updatedAt"))
            lines.append(f"📨 {when + '已' if when else '之前已'}发过请求，对方还没有通过")
        ref = res.get("recipientRef")
        if not ref:
            lines += ["", "⚠️ 找到了这个用户，但微信没有提供添加凭证，暂时无法从这里添加"
                          "（对方可能关闭了「通过微信号添加我」）。"]
            return "\n".join(lines), None
        lines.append(f"验证消息：「{_esc(one_line(greeting, 300))}」" if greeting else "验证消息：（无）")
        lines.append("")
        if not greeting:
            lines.append("💡 可以在微信号后面附上验证消息，例如 <code>/add 微信号 你好，我是…</code>")
        lines.append("⏳ 请在 10 分钟内确认发送。")
        base = {"ref": ref, "query": query, "greeting": greeting, "wecom": is_wecom}
        if is_wecom:
            buttons = [
                [Button.inline("📨 添加企业微信联系人", self._make_ui_token({"action": "add_send", "mode": "plain", **base}))],
                [Button.inline("❌ 取消", self._make_ui_token({"action": "cancel"}))],
            ]
        else:
            buttons = [
                [Button.inline("📨 发送好友请求", self._make_ui_token({"action": "add_send", "mode": "plain", **base})),
                 Button.inline("🔒 发送（仅聊天）", self._make_ui_token({"action": "add_send", "mode": "chats_only", **base}))],
                [Button.inline("❌ 取消", self._make_ui_token({"action": "cancel"}))],
            ]
        return "\n".join(lines), buttons

    # --- Address Book Mini App (/contacts in private chat) ---------------------------
    async def cmd_contacts(self, event, arg: str = "") -> None:
        """Private `/contacts [tab]` (alias `/txl`) command: open WeChat Address Book Mini App."""
        wa = getattr(self, "web_app", None)
        if wa is None:
            await event.reply(
                "没有配置 Mini App 服务地址（<code>WEB_APP_URL</code>），无法打开微信通讯录 Mini App。\n\n"
                "你仍可使用私聊命令：<code>/find</code> 搜索联系人/群 · <code>/requests</code> 好友请求 · "
                "<code>/labels</code> 标签 · <code>/add</code> 添加好友 · <code>/newgroup</code> 建群。",
                parse_mode="html",
            )
            return
        if not self.wx_ready:
            await event.reply(
                "🔐 微信尚未登录，请先在手机微信上确认登录或扫码登录，也可以点击下方按钮重新发起登录。",
                buttons=self._wx_login_buttons(),
            )
            return
        raw = (arg or "").strip().lower()
        tab_aliases = {
            "requests": "requests", "new": "requests", "新朋友": "requests", "好友请求": "requests",
            "chats_only": "chats_only", "chatsonly": "chats_only", "仅聊天": "chats_only",
            "groups": "groups", "group": "groups", "群聊": "groups",
            "labels": "labels", "label": "labels", "标签": "labels",
            "oa": "oa", "公众号": "oa", "服务号": "oa",
            "wecom": "wecom", "openim": "wecom", "企业微信": "wecom",
            "blocked": "blocked", "blacklist": "blocked", "黑名单": "blocked", "已拉黑": "blocked",
            "add": "add", "添加": "add", "加好友": "add",
        }
        tab = tab_aliases.get(raw, "main")
        wa.maybe_prewarm_directory()
        await event.reply(
            _CONTACT_OPEN_PROMPT,
            parse_mode="html",
            buttons=[[Button.url("通讯录", wa.directory_link(tab=tab))]],
            link_preview=False,
        )

    # --- contact card (/contact in a bridged chat) -----------------------------------
    async def cmd_contact(
        self, chat_id: int, reply_to: int | None, wx_id: str, *, cmd_msg_id: int | None = None,
    ) -> None:
        """`/contact` (alias `/info`) inside a bridged chat: Mini App button when configured, else card."""
        async def say(text: str, buttons=None) -> None:
            await self.bot.send_message(
                chat_id, text, parse_mode="html", buttons=buttons, reply_to=reply_to, link_preview=False,
            )

        if not self.wx_ready:
            await say("🔐 微信尚未登录，登录后再查看联系人资料。")
            return
        if is_group_id(wx_id):
            await say("👥 这是微信群聊，没有好友资料和朋友圈权限可设置。")
            return
        if (wa := getattr(self, "web_app", None)) is not None:
            wa.maybe_prewarm_contact(wx_id)
            await self._reply_and_cleanup_cmd(
                chat_id, wx_id, cmd_msg_id, _CONTACT_OPEN_PROMPT,
                parse_mode="html", buttons=[[Button.url("好友资料", wa.contact_link(wx_id))]],
                link_preview=False, delay=self._panel_notice_ttl, label="/contact miniapp",
            )
            return
        try:
            card, buttons = await self.contact_card(wx_id)
        except WeChatError as e:
            card, buttons = f"⚠️ 读取联系人资料失败：{_esc(friendly(e.code))}", None
        await say(card, buttons)

    async def contact_card(
        self, wx_id: str, *, note: str = "", labels_override: list[dict] | None = None,
    ) -> tuple[str, list | None]:
        if is_group_id(wx_id):
            return "👥 这是微信群聊，没有好友资料和朋友圈权限可设置。", None
        contact = await self.wx.contact(wx_id)
        name = contact.get("displayName") or contact.get("remark") or contact.get("nickname") or wx_id
        relation = contact.get("relation")
        raw_starred = contact.get("starred")
        raw_blocked = contact.get("blocked")
        marks_supported = isinstance(raw_starred, bool) or isinstance(raw_blocked, bool)
        starred = bool(raw_starred) if isinstance(raw_starred, bool) else False
        blocked = bool(raw_blocked) if isinstance(raw_blocked, bool) else False
        header_tags: list[str] = []
        if starred:
            header_tags.append("⭐ 星标朋友")
        if blocked:
            header_tags.append("🚫 已加入黑名单")
        lines = [f"👤 <b>{_esc(name)}</b>" + (f"  {' · '.join(header_tags)}" if header_tags else "")]
        if relation:
            lines.append(RELATIONS.get(relation, _esc(relation)))
        lines.append("")
        alias = contact.get("alias")
        lines.append(f"微信号：<code>{_esc(alias or wx_id)}</code>")
        if alias and alias != wx_id:
            lines.append(f"wxid：<code>{_esc(wx_id)}</code>")
        if (nick := contact.get("nickname")) and nick != name:
            lines.append(f"昵称：{_esc(nick)}")
        if remark := contact.get("remark"):
            lines.append(f"备注：{_esc(remark)}" + ("（正在与微信同步…）" if contact.get("remarkPending") else ""))
        elif contact.get("remarkPending"):
            lines.append("备注：正在与微信同步…")
        if reg := format_contact_region(contact):
            lines.append(f"地区：{_esc(reg)}")
        if sig := str(contact.get("signature") or "").strip():
            lines.append(f"签名：{_esc(one_line(sig, 120))}")
        if src_label := format_contact_source(contact):
            lines.append(f"来源：{_esc(src_label)}")
        if added_at := format_contact_added_at(contact):
            lines.append(f"添加时间：{_esc(added_at)}")
        if wecom := extract_wecom_profile(contact):
            if wecom["company"]:
                lines.append(f"企业：{_esc(wecom['company'])}")
            for info in wecom["customInfo"][:5]:
                if info["title"] and info["text"]:
                    lines.append(f"{_esc(info['title'])}：{_esc(info['text'])}")
                else:
                    lines.append(_esc(info["title"] or info["text"]))
            if wecom["channelsUsername"]:
                lines.append(f"视频号：<code>{_esc(wecom['channelsUsername'])}</code>")
        raw_labels = contact.get("labels")
        contact_labels = (
            [lb for lb in raw_labels if isinstance(lb, dict) and lb.get("name")]
            if isinstance(raw_labels, list) else []
        )
        shown_labels = labels_override if labels_override is not None else contact_labels
        if shown_labels:
            label_names = "、".join(_esc(lb.get("name")) for lb in shown_labels if lb.get("name"))
            if label_names:
                sync_suffix = (
                    "（同步中…）"
                    if (
                        labels_override is not None
                        and {lb.get("id") for lb in labels_override} != {lb.get("id") for lb in contact_labels}
                    )
                    else ""
                )
                lines.append(f"标签：{label_names}{sync_suffix}")
        privacy: dict | None = None
        version = ""
        why = ""
        if relation != "non_contact":
            privacy = contact.get("privacy") or None
            version = str(contact.get("privacyVersion") or "")
            if not privacy and contact.get("privacyUnavailable"):
                why = friendly(contact["privacyUnavailable"])
        buttons: list = []
        if privacy:
            current = {k: bool(privacy.get(k)) for k in PRIVACY_FIELDS}

            def toggle(field: str, value: bool):
                return self._make_ui_token({"action": "ct_privacy", "wx_id": wx_id, "field": field,
                                            "value": value, "privacy": current, "version": version})

            def choice(label: str, chats_only: bool):
                if current["chatsOnly"] == chats_only:  # already chosen: pressing it changes nothing
                    return Button.inline(f"🔘 {label}", self._make_ui_token({"action": "ct_noop"}))
                return Button.inline(f"⚪ {label}", toggle("chatsOnly", chats_only))

            lines += ["", "<b>🔐 朋友权限</b>"]
            buttons.append([choice("聊天、朋友圈等", False), choice("仅聊天", True)])
            if current["chatsOnly"]:
                lines.append("仅聊天（互相看不到朋友圈）")
            else:
                mine, theirs = current["hideMyPosts"], current["hideTheirPosts"]
                lines.append("聊天、朋友圈等 · 朋友圈" + (
                    "互不可见" if mine and theirs else "不让 TA 看我" if mine else "不看 TA" if theirs
                    else "互相可见"))
                buttons.append([Button.inline(f"{'✅' if current[f] else '⬜'} {label}", toggle(f, not current[f]))
                                for f, label in MOMENT_FLAGS])
        elif why:
            lines += ["", f"<i>朋友圈权限暂时读不到：{_esc(why)}</i>"]
        if note:
            lines += ["", note]
        extra_row: list = []
        if relation != "non_contact" and version and not _is_openim(wx_id):
            extra_row.append(Button.inline("🏷 编辑标签", self._make_ui_token({"action": "lb_open", "wx_id": wx_id})))
        if relation != "non_contact" and (wa := getattr(self, "web_app", None)) is not None:
            extra_row.append(Button.url("📸 朋友圈", wa.moments_link(author=wx_id)))
        if extra_row:
            buttons.append(extra_row)
        self_id = str(getattr(self, "_self_wxid", "") or "").strip()
        if relation == "friend" and version and marks_supported and (not self_id or wx_id != self_id):
            star_btn = Button.inline(
                "☆ 取消星标" if starred else "⭐ 设为星标",
                self._make_ui_token({"action": "ct_star", "wx_id": wx_id, "starred": not starred}),
            )
            block_btn = (
                Button.inline(
                    "🔓 移出黑名单",
                    self._make_ui_token({"action": "ct_block", "wx_id": wx_id, "blocked": False, "name": name}),
                )
                if blocked
                else Button.inline(
                    "🚫 加入黑名单",
                    self._make_ui_token({"action": "ct_block_ask", "wx_id": wx_id, "name": name}),
                )
            )
            buttons.append([star_btn, block_btn])
        last = [Button.inline("🔄 刷新", self._make_ui_token({"action": "ct_refresh", "wx_id": wx_id, "live": True}))]
        if relation == "friend":
            last.append(Button.inline("🗑 删除好友", self._make_ui_token(
                {"action": "ct_remove_ask", "wx_id": wx_id, "name": name})))
        buttons.append(last)
        return "\n".join(lines), buttons

    # --- button presses ---------------------------------------------------------------
    async def on_contact_ui(self, event, payload: dict) -> None:
        if not self.wx_ready:
            await event.answer("微信还没有登录，请先 /wxlogin", alert=True)
            return
        action = payload.get("action")
        handler = {
            "fr_view": self._ui_request_view,
            "fr_accept": self._ui_request_accept,
            "fr_delete": self._ui_request_delete,
            "add_send": self._ui_add_send,
            "ct_refresh": self._ui_contact_refresh,
            "ct_privacy": self._ui_contact_privacy,
            "ct_star": self._ui_contact_star,
            "ct_block_ask": self._ui_contact_block_ask,
            "ct_block": self._ui_contact_block,
            "ct_noop": self._ui_noop,
            "ct_remove_ask": self._ui_contact_remove_ask,
            "ct_remove": self._ui_contact_remove,
            "ct_card_send": self._ui_card_send,
        }.get(action)
        if handler is None:
            await event.answer()
            return
        try:
            await handler(event, payload)
        except WeChatError as e:
            await self._edit_ui_msg(event, f"⚠️ 操作失败：{_esc(friendly(e.code))}")
        except Exception as e:
            log.exception("Contact action %s failed", action)
            await self._edit_ui_msg(event, f"⚠️ 操作失败：{_esc(type(e).__name__)}")

    async def _fresh_request(self, rid: str) -> dict | None:
        try:
            return await self.wx.contact_request(rid)
        except WeChatError as e:
            if e.status in (404, 410):
                return None
            raise

    async def _ui_request_view(self, event, p: dict) -> None:
        await event.answer()
        req = await self._fresh_request(p["rid"])
        if req is None:
            await self._edit_ui_msg(event, f"这条好友请求（{_esc(p.get('name'))}）已经不在了。")
            return
        text, buttons = self._request_card(req)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_request_accept(self, event, p: dict) -> None:
        name, peer, mode = p.get("name") or "?", p.get("peer") or "", p.get("mode")
        await event.answer("正在通过…")
        req = await self._fresh_request(p["rid"])
        if req is None or not req.get("actionable") or req.get("state") == "contact":
            if req is not None and req.get("state") == "contact":
                await self._edit_ui_msg(event, f"🤝 <b>{_esc(name)}</b> 已经是你的微信好友了。",
                                        [await self._open_chat_button(req.get("peerId") or peer, name)])
            else:
                await self._edit_ui_msg(event, f"⚠️ {_esc(CONTACT_ERRORS['contact_request_not_actionable'])}")
            return
        version = str(req.get("version") or "")
        target_peer = req.get("peerId") or peer
        if mode == "chats_only" and _is_openim(target_peer):
            await self._request_failed(event, p["rid"], friendly("wecom_privacy_unsupported"))
            return
        await self._edit_ui_msg(event, f"⏳ 正在通过 <b>{_esc(name)}</b> 的好友请求…")
        privacy = CHATS_ONLY if mode == "chats_only" else None
        key = f"fr-accept-{_digest(p['rid'], version)}-{mode}"
        try:
            op = await self.wx.accept_contact_request(p["rid"], version, key, privacy)
        except WeChatError as e:
            await self._request_failed(event, p["rid"], friendly(e.code))
            return
        if op.get("state") not in OP_OK:
            await self._request_failed(event, p["rid"], op_error(op))
            return
        peer = req.get("peerId") or peer
        text = f"✅ 已通过 <b>{_esc(name)}</b> 的好友请求" + ("（仅聊天）" if mode == "chats_only" else "")
        if mode == "chat":
            try:
                thread = await self.wx.thread(peer)
            except WeChatError:
                thread = {"id": peer, "kind": "direct", "displayName": name}
            noun = self._thread_noun(peer, thread)
            try:
                chat = await self.ensure_chat(thread)
            except Exception:
                log.exception("Could not open a Telegram %s for %s", noun, peer)
                chat = None
            if chat is None:
                if getattr(self, "_needs_manual_group_bind", lambda _t: False)(thread):
                    title_hint = self._title(await self._named_thread(thread))
                    await self._edit_ui_msg(
                        event,
                        text + f"\n\n➕ 请为「<b>{_esc(title_hint)}</b>」新建或选择一个 Telegram 群：",
                        self._bind_group_buttons(peer, title_hint),
                    )
                    return
                text += f"\n⚠️ 无法建立 Telegram {noun}，请查看我刚发的提示。"
            else:
                text += f"\n💬 已建立 Telegram {noun}：<b>{_esc(self._link_title(peer) or self._title(thread))}</b>"
                jump = await self._chat_jump_url(peer)
                await self._edit_ui_msg(event, text, [[Button.url("💬 打开聊天", jump)]] if jump else None)
                return
            await self._edit_ui_msg(event, text)
            return
        await self._edit_ui_msg(event, text, [await self._open_chat_button(peer, name)])

    async def _request_failed(self, event, rid: str, reason: str) -> None:
        try:
            req = await self._fresh_request(rid)
        except WeChatError:
            req = None
        if req is None:
            await self._edit_ui_msg(event, f"⚠️ 操作失败：{_esc(reason)}")
            return
        text, buttons = self._request_card(req, note=f"⚠️ 操作失败：{_esc(reason)}")
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_request_delete(self, event, p: dict) -> None:
        name = p.get("name") or "?"
        await event.answer("正在删除…")
        req = await self._fresh_request(p["rid"])
        if req is None:
            await self._edit_ui_msg(event, f"🗑 <b>{_esc(name)}</b> 的好友请求记录已经不在了。")
            return
        version = str(req.get("version") or "")
        key = f"fr-delete-{_digest(p['rid'], version)}"
        op = await self.wx.delete_contact_request(p["rid"], version, key)
        if op.get("state") not in OP_OK:
            await self._request_failed(event, p["rid"], op_error(op))
            return
        await self._edit_ui_msg(
            event, f"🗑 已删除 <b>{_esc(name)}</b> 的好友请求记录。\n只删除了本地记录，不会拒绝对方，对方也不会收到通知。")

    async def _ui_add_send(self, event, p: dict) -> None:
        query, mode = p.get("query") or "", p.get("mode")
        is_wecom = bool(p.get("wecom")) or _is_openim(query)
        if mode == "chats_only" and is_wecom:
            await event.answer(friendly("wecom_privacy_unsupported"), alert=True)
            await self._edit_ui_msg(event, f"⚠️ 发送失败：{_esc(friendly('wecom_privacy_unsupported'))}")
            return
        await event.answer("正在发送…")
        await self._edit_ui_msg(event, f"⏳ 正在向 <code>{_esc(query)}</code> 发送好友请求…")
        key = f"fr-send-{_digest(p['ref'])}-{mode}"
        try:
            op = await self.wx.send_contact_request(p["ref"], p.get("greeting") or "", key,
                                                    CHATS_ONLY if mode == "chats_only" else None)
        except WeChatError as e:
            await self._edit_ui_msg(event, f"⚠️ 发送失败：{_esc(friendly(e.code))}")
            return
        if op.get("state") not in OP_OK:
            await self._edit_ui_msg(event, f"⚠️ 发送失败：{_esc(op_error(op))}")
            return
        result = op.get("result") if isinstance(op.get("result"), dict) else {}
        if result.get("wecomOutcome") == "added":
            if (wa := getattr(self, "web_app", None)) is not None:
                wa.invalidate_directory()
            added_id = str(
                result.get("contactId") or result.get("peerId") or (query if _is_openim(query) else "")
            ).strip()
            buttons = [await self._open_chat_button(added_id, query)] if added_id else None
            await self._edit_ui_msg(event, f"✅ 已直接添加企业微信联系人 <code>{_esc(query)}</code>。", buttons)
            return
        text = (f"📨 已向 <code>{_esc(query)}</code> 发送好友请求"
                + ("（仅聊天）" if mode == "chats_only" else "") + "。\n"
                "对方通过后，可以用 <code>/open</code> 发起聊天；发送 <code>/requests</code> 查看等待中的请求。")
        await self._edit_ui_msg(event, text)

    async def _ui_contact_refresh(self, event, p: dict) -> None:
        wx_id, note = p["wx_id"], ""
        if not p.get("live"):  # "back" from another screen: just redraw
            await event.answer()
        else:
            # Ask WeChat itself, so a remark set on the phone (or missing from an old profile) shows up
            await event.answer("正在向微信刷新…")
            try:
                op = await self.wx.refresh_contact(wx_id)
                if op.get("state") not in OP_OK:
                    note = f"<i>向微信刷新没有完成：{_esc(op_error(op))}</i>"
            except WeChatError as e:
                note = f"<i>向微信刷新失败：{_esc(friendly(e.code))}</i>"
            self._forget_names(wx_id)
        text, buttons = await self.contact_card(wx_id, note=note)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_noop(self, event, p: dict) -> None:
        await event.answer("当前已经是这个设置")

    async def _ui_contact_privacy(self, event, p: dict) -> None:
        wx_id, field = p["wx_id"], p["field"]
        await event.answer("正在修改…")
        desired = dict(p.get("privacy") or {})
        desired[field] = bool(p.get("value"))
        key = f"ct-privacy-{secrets.token_hex(8)}"
        try:
            op = await self.wx.update_contact_privacy(wx_id, desired, p.get("version") or "", key)
            note = "✅ 已更新" if op.get("state") in OP_OK else f"⚠️ 修改失败：{_esc(op_error(op))}"
        except WeChatError as e:
            note = f"⚠️ 修改失败：{_esc(friendly(e.code))}"
        text, buttons = await self.contact_card(wx_id, note=note)
        await self._edit_ui_msg(event, text, buttons)

    async def _apply_contact_mark(self, wx_id: str, field: str, value: bool) -> tuple[bool, str, bool]:
        """Set `starred` or `blocked` on a friend, retrying once on `stale_contact_privacy`.

        Returns `(ok, note_or_error, syncing)`.
        """
        contact = await self.wx.contact(wx_id)
        if contact.get("relation") != "friend":
            return False, friendly("ordinary_contact_required"), False
        if isinstance(contact.get(field), bool) and contact.get(field) is value:
            return True, "", False
        setter = self.wx.set_contact_starred if field == "starred" else self.wx.set_contact_blocked
        op: dict = {}
        for attempt in range(2):
            version = str(contact.get("privacyVersion") or "")
            if not version:
                why = contact.get("privacyUnavailable")
                return False, friendly(why) if why else "暂时读不到资料版本，无法修改", False
            try:
                op = await setter(wx_id, value, version)
            except WeChatError as e:
                if e.code != "stale_contact_privacy" or attempt:
                    return False, friendly(e.code), False
                contact = await self.wx.contact(wx_id)
                continue
            if op.get("state") in OP_OK:
                break
            res_op = op.get("result") if isinstance(op.get("result"), dict) else {}
            err_op = op.get("error") if isinstance(op.get("error"), dict) else {}
            code = str(res_op.get("code") or op.get("reason") or err_op.get("code") or "")
            if code == "stale_contact_privacy" and not attempt:
                contact = await self.wx.contact(wx_id)
                continue
            if res_op.get("remoteOutcome") == "unknown" and res_op.get("retryable") is True:
                return False, "没有收到微信回执，结果不确定，请稍后重试", False
            return False, op_error(op), False
        if (wa := getattr(self, "web_app", None)) is not None:
            wa.invalidate_contact(wx_id)
        syncing = False
        if _is_openim(wx_id):
            try:
                fresh = await self.wx.contact(wx_id)
                syncing = fresh.get(field) is not value
            except WeChatError:
                syncing = True
        return True, "", syncing

    async def _ui_contact_star(self, event, p: dict) -> None:
        wx_id = p["wx_id"]
        starred = bool(p.get("starred"))
        await event.answer("正在设置…")
        ok, err, syncing = await self._apply_contact_mark(wx_id, "starred", starred)
        if not ok:
            note = f"⚠️ 设置星标失败：{_esc(err)}"
        elif syncing:
            note = "✅ 已提交，等待企业微信同步…"
        else:
            note = "⭐ 已设为星标朋友" if starred else "☆ 已取消星标朋友"
        text, buttons = await self.contact_card(wx_id, note=note)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_contact_block_ask(self, event, p: dict) -> None:
        await event.answer()
        name = p.get("name") or p["wx_id"]
        buttons = [[
            Button.inline("🚫 确认加入黑名单", self._make_ui_token(
                {"action": "ct_block", "wx_id": p["wx_id"], "blocked": True, "name": name})),
            Button.inline("↩️ 返回", self._make_ui_token({"action": "ct_refresh", "wx_id": p["wx_id"]})),
        ]]
        await self._edit_ui_msg(
            event,
            f"确定要将 <b>{_esc(name)}</b> 加入黑名单吗？\n\n"
            "加入黑名单后，你将不再收到对方的消息和通话，聊天记录仍会保留，随时可以移出黑名单。",
            buttons,
        )

    async def _ui_contact_block(self, event, p: dict) -> None:
        wx_id = p["wx_id"]
        blocked = bool(p.get("blocked"))
        await event.answer("正在设置…")
        ok, err, syncing = await self._apply_contact_mark(wx_id, "blocked", blocked)
        if not ok:
            note = f"⚠️ 操作失败：{_esc(err)}"
        elif syncing:
            note = "✅ 已提交，等待企业微信同步…"
        else:
            note = "🚫 已加入黑名单" if blocked else "🔓 已移出黑名单"
        text, buttons = await self.contact_card(wx_id, note=note)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_contact_remove_ask(self, event, p: dict) -> None:
        await event.answer()
        noun = self._thread_noun(p["wx_id"])
        name = p.get("name") or p["wx_id"]
        buttons = [[
            Button.inline("⚠️ 确认删除", self._make_ui_token(
                {"action": "ct_remove", "wx_id": p["wx_id"], "name": name, "key": secrets.token_hex(8)})),
            Button.inline("↩️ 返回", self._make_ui_token({"action": "ct_refresh", "wx_id": p["wx_id"]})),
        ]]
        await self._edit_ui_msg(
            event,
            f"确定要删除微信好友 <b>{_esc(name)}</b> 吗？\n\n删除后聊天记录仍会保留，当前{noun}的绑定也不会变；"
            f"之后想再加回来需要重新发送好友请求。",
            buttons)

    async def _ui_contact_remove(self, event, p: dict) -> None:
        name = p.get("name") or p["wx_id"]
        await event.answer("正在删除…")
        op = await self.wx.remove_contact(p["wx_id"], f"ct-remove-{p.get('key') or secrets.token_hex(8)}")
        if op.get("state") not in OP_OK:
            text, buttons = await self.contact_card(p["wx_id"], note=f"⚠️ 删除失败：{_esc(op_error(op))}")
            await self._edit_ui_msg(event, text, buttons)
            return
        noun = self._thread_noun(p["wx_id"])
        await self._edit_ui_msg(event, f"🗑 已删除微信好友 <b>{_esc(name)}</b>。聊天记录和当前{noun}的绑定都保留。")

    # --- shared contact cards: incoming add-friend button & /card sending ------------
    def _make_card_add_token(self, wx_msg_id: str, name: str, recipient_ref: str) -> bytes:
        tokens = self._card_add_tokens
        while len(tokens) >= 400:
            tokens.popitem(last=False)
        tok = secrets.token_hex(6)
        tokens[tok] = (wx_msg_id, name, recipient_ref)
        return f"ccadd:{tok}".encode()

    async def _contact_card_buttons(self, msg: dict) -> list | None:
        """Inline button for a shared WeChat contact card (add stranger or open existing friend's chat)."""
        summary = msg.get("summary")
        if not isinstance(summary, dict) or summary.get("kind") != "contact_card":
            return None
        if summary.get("isSelf") is True or summary.get("cardKind") == "channels":
            return None
        name = (
            str(summary.get("nickname") or "").strip()
            or str(summary.get("alias") or "").strip()
            or str(summary.get("username") or "").strip()
            or "对方"
        )
        contact_id = str(summary.get("contactId") or "").strip()
        if contact_id:
            if (
                contact_id == self._self_wxid
                or contact_id == str(msg.get("threadId") or "").strip()
                or is_group_id(contact_id)
                or contact_id in _CARD_SYSTEM_IDS
            ):
                return None
            display_name = self._known_remark(contact_id) or name
            return [await self._open_chat_button(contact_id, display_name, preserve_text=True)]
        ref = str(summary.get("recipientRef") or "").strip()
        if not ref:
            return None
        return [[Button.inline("➕ 添加微信好友", self._make_card_add_token(str(msg.get("id") or ""), name, ref))]]

    async def _edit_card_buttons(self, event, buttons) -> None:
        """Update only the inline buttons of a bridged contact-card message (photo or text)."""
        if not hasattr(event, "edit"):
            return
        try:
            await event.edit(buttons=buttons)
        except errors.MessageNotModifiedError:
            pass
        except Exception as e:
            log.debug("Could not update contact-card buttons: %s", e)

    async def _on_card_add_callback(self, event, token: str) -> None:
        if event.sender_id != self.owner_id:
            await event.answer("只有桥接账号本人可以操作", alert=True)
            return
        if token == "sent":
            await event.answer("已发送过好友请求，请等待对方通过")
            return
        if token == "added":
            await event.answer("已添加为联系人")
            return
        if not self.wx_ready:
            await event.answer("微信还没有登录，请先 /wxlogin", alert=True)
            return
        hit = self._card_add_tokens.get(token)
        wx_msg_id, name, cached_ref = hit if hit else ("", "", "")
        if not wx_msg_id:
            msg_id = (
                getattr(event, "message_id", None)
                or getattr(event, "msg_id", None)
                or getattr(getattr(event, "message", None), "id", None)
            )
            if event.chat_id is not None and msg_id is not None:
                entry = self.store.wx_entry_for_tg(event.chat_id, msg_id, side="bot")
                if entry and entry[1]:
                    wx_msg_id = entry[1]
        fresh_ref = ""
        card_username = ""
        if wx_msg_id:
            try:
                fresh = await self.wx.message(wx_msg_id)
            except WeChatError:
                fresh = None
            fsum = fresh.get("summary") if isinstance(fresh, dict) else None
            if isinstance(fsum, dict) and fsum.get("kind") == "contact_card":
                card_username = str(fsum.get("username") or "").strip()
                fname = (
                    str(fsum.get("nickname") or "").strip()
                    or str(fsum.get("alias") or "").strip()
                    or str(fsum.get("username") or "").strip()
                )
                if fname:
                    name = fname
                if fsum.get("isSelf") is True:
                    await self._edit_card_buttons(event, None)
                    await event.answer("这是你自己的微信名片", alert=True)
                    return
                if contact_id := str(fsum.get("contactId") or "").strip():
                    await self._edit_card_buttons(
                        event, [await self._open_chat_button(contact_id, name or contact_id, preserve_text=True)]
                    )
                    await event.answer(f"🤝 {name or contact_id} 已经是你的微信好友了")
                    return
                fresh_ref = str(fsum.get("recipientRef") or "").strip()
        ref = fresh_ref or cached_ref
        name = name or "对方"
        if not ref:
            await event.answer("无法获取该名片的添加凭证（名片可能已撤回或不支持直接添加）", alert=True)
            return
        key = f"cc-add-{_digest(wx_msg_id, ref)}"
        try:
            op = await self.wx.send_contact_request(ref, "", key)
        except WeChatError as e:
            reason = (
                "名片添加凭证已过期，请稍后重试"
                if e.code in ("stale_recipient_reference", "invalid_recipient_reference")
                else friendly(e.code)
            )
            await event.answer(f"⚠️ 发送失败：{reason}", alert=True)
            return
        if op.get("state") not in OP_OK:
            res_obj = op.get("result") if isinstance(op.get("result"), dict) else {}
            err_obj = op.get("error") if isinstance(op.get("error"), dict) else {}
            code = res_obj.get("code") or op.get("reason") or err_obj.get("code")
            reason = (
                "名片添加凭证已过期，请稍后重试"
                if code in ("stale_recipient_reference", "invalid_recipient_reference")
                else op_error(op)
            )
            await event.answer(f"⚠️ 发送失败：{reason}", alert=True)
            return
        self._card_add_tokens.pop(token, None)
        res_obj = op.get("result") if isinstance(op.get("result"), dict) else {}
        if res_obj.get("wecomOutcome") == "added":
            if (wa := getattr(self, "web_app", None)) is not None:
                wa.invalidate_directory()
            added_id = str(
                res_obj.get("contactId")
                or res_obj.get("peerId")
                or (card_username if _is_openim(card_username) else "")
            ).strip()
            btns = (
                [await self._open_chat_button(added_id, name, preserve_text=True)]
                if added_id else [[Button.inline("✅ 已添加为联系人", b"ccadd:added")]]
            )
            await self._edit_card_buttons(event, btns)
            await event.answer(f"✅ 已直接添加 {name[:32]} 为企业微信联系人")
            return
        await self._edit_card_buttons(event, [[Button.inline("📨 已发送好友请求", b"ccadd:sent")]])
        await event.answer(f"✅ 已向 {name[:32]} 发送微信好友请求")

    def _is_shareable_card_contact(self, cid: str, raw: dict) -> bool:
        if not cid or len(cid) > 256 or any(ch.isspace() for ch in cid):
            return False
        if cid == self._self_wxid or cid in _CARD_SYSTEM_IDS:
            return False
        if is_group_id(cid) or _is_openim(cid) or cid.endswith("@stranger"):
            return False
        cls = raw.get("classification") or {}
        if cls.get("category") == "system":
            return False
        if raw.get("relation") == "non_contact" and not _is_official_account(raw):
            return False
        return True

    async def _card_share_candidates(self, query: str, limit: int = 8) -> list[dict]:
        q = query.strip()
        items: list[dict] = []
        seen: set[str] = set()

        def add(raw: dict) -> None:
            cid = str(raw.get("id") or "").strip()
            if not cid or cid in seen or not self._is_shareable_card_contact(cid, raw):
                return
            seen.add(cid)
            remark = self._known_remark(cid)
            name = (
                remark
                or str(raw.get("displayName") or "").strip()
                or str(raw.get("remark") or "").strip()
                or str(raw.get("nickname") or "").strip()
                or cid
            )
            items.append({
                "id": cid,
                "name": name,
                "is_oa": _is_official_account(raw) or _is_official_account(cid),
            })

        if not q:
            try:
                for t in await self.wx.list_threads(limit=30):
                    if t.get("kind") != "group":
                        add(t)
                        if len(items) >= limit:
                            return items
            except WeChatError:
                pass
            try:
                for c in await self.wx.search_contacts("", limit=limit, relation="friend"):
                    add(c)
                    if len(items) >= limit:
                        break
            except WeChatError:
                pass
            return items[:limit]

        try:
            for c in await self.wx.search_contacts(q, limit=limit, relation="friend"):
                add(c)
        except WeChatError:
            pass
        if len(items) < limit:
            try:
                for c in await self.wx.search_contacts(q, limit=limit, relation="all"):
                    if _is_official_account(c) or c.get("relation") in (None, "friend"):
                        add(c)
            except WeChatError:
                pass
        if len(items) < limit:
            ql = q.lower()
            try:
                for t in await self.wx.list_threads(limit=30):
                    if t.get("kind") == "group":
                        continue
                    name = str(t.get("displayName") or "")
                    tid = str(t.get("id") or "")
                    if ql in name.lower() or ql in tid.lower():
                        add(t)
            except WeChatError:
                pass
        return items[:limit]

    def _extract_card_send_ids(self, res: dict | None) -> tuple[str | None, str | None]:
        if not isinstance(res, dict):
            return None, None
        res_inner = res.get("result") if isinstance(res.get("result"), dict) else {}
        server = self.store._norm_id(
            res.get("serverMessageId") or res_inner.get("serverMessageId")
            or res.get("serverId") or res_inner.get("serverId")
        )
        raw_local = res.get("localMessageId") or res_inner.get("localMessageId") or res_inner.get("messageId")
        if not raw_local:
            mids = res_inner.get("messageIds")
            if isinstance(mids, list) and mids:
                raw_local = mids[0]
        local = self.store._norm_id(raw_local)
        return local, server

    def _remember_contact_region(self, contact_id: str, region: str) -> None:
        """Cache a contact's region seen on WeChat contact cards as a last-resort fallback."""
        cid = (contact_id or "").strip()
        reg = _normalize_wx_text(region)
        if not cid or not reg or is_group_id(cid):
            return
        self._contact_card_regions[cid] = reg
        self._contact_card_regions.move_to_end(cid)
        while len(self._contact_card_regions) > 500:
            self._contact_card_regions.popitem(last=False)

    def _note_sent_card_echo(self, thread_id: str, msg: dict) -> None:
        """Cache outgoing contact-card echoes from `message.committed` and wake pending `/card` renders."""
        if not isinstance(msg, dict):
            return
        raw_sum = msg.get("summary")
        is_card = (
            msg.get("type") in CONTACT_CARD_TYPES
            or (isinstance(raw_sum, dict) and raw_sum.get("kind") == "contact_card")
        )
        if not is_card:
            return
        now = time.monotonic()
        stale = [k for k, (_, ts) in self._sent_card_echoes.items() if now - ts > 60.0]
        for k in stale:
            self._sent_card_echoes.pop(k, None)
        keys: list[tuple[str, str]] = []
        if sid := self.store._norm_id(msg.get("serverId")):
            keys.append((thread_id, f"srv:{sid}"))
        if mid := self.store._norm_id(msg.get("id")):
            keys.append((thread_id, f"loc:{mid}"))
        for key in keys:
            self._sent_card_echoes[key] = (msg, now)
            for ev in self._sent_card_waiters.get(key) or ():
                ev.set()

    @staticmethod
    def _is_contact_card_wx_msg(wx_msg: object) -> bool:
        if not isinstance(wx_msg, dict):
            return False
        raw_sum = wx_msg.get("summary")
        return isinstance(raw_sum, dict) and raw_sum.get("kind") == "contact_card"

    async def _probe_sent_card_wx_msg(
        self, thread_id: str, local_id: str | None, server_id: str | None,
    ) -> tuple[dict | None, str | None]:
        keys: list[tuple[str, str]] = []
        if local_id:
            keys.append((thread_id, f"loc:{local_id}"))
        if server_id:
            keys.append((thread_id, f"srv:{server_id}"))
        for key in keys:
            hit = self._sent_card_echoes.get(key)
            if hit is not None and self._is_contact_card_wx_msg(hit[0]):
                msg = hit[0]
                return msg, self.store._norm_id(msg.get("id")) or local_id

        if local_id:
            try:
                wx_msg = await self.wx.message(local_id)
            except (WeChatError, Exception):
                wx_msg = None
            if self._is_contact_card_wx_msg(wx_msg):
                return wx_msg, self.store._norm_id(wx_msg.get("id")) or local_id

        if server_id:
            try:
                recent = await self.wx.thread_messages(thread_id, limit=10)
            except (WeChatError, Exception):
                recent = []
            for item in recent:
                if not isinstance(item, dict):
                    continue
                if self.store._norm_id(item.get("serverId")) != server_id:
                    continue
                cand_id = self.store._norm_id(item.get("id")) or local_id
                if self._is_contact_card_wx_msg(item):
                    return item, cand_id
                if cand_id:
                    try:
                        full = await self.wx.message(cand_id)
                    except (WeChatError, Exception):
                        full = None
                    if self._is_contact_card_wx_msg(full):
                        return full, self.store._norm_id(full.get("id")) or cand_id
        return None, local_id

    async def _fetch_sent_card_wx_msg(
        self, thread_id: str, local_id: str | None, server_id: str | None,
    ) -> tuple[dict | None, str | None]:
        wx_msg, resolved_local = await self._probe_sent_card_wx_msg(thread_id, local_id, server_id)
        if wx_msg is not None or not (local_id or server_id):
            return wx_msg, resolved_local
        wait_budget = float(getattr(self, "_card_commit_wait", 0.0) or 0.0)
        if wait_budget <= 0:
            return None, resolved_local
        poll_interval = max(0.05, float(getattr(self, "_card_commit_poll", 0.25) or 0.25))
        keys: list[tuple[str, str]] = []
        if local_id:
            keys.append((thread_id, f"loc:{local_id}"))
        if server_id:
            keys.append((thread_id, f"srv:{server_id}"))
        ev = asyncio.Event()
        for key in keys:
            self._sent_card_waiters.setdefault(key, []).append(ev)
        try:
            deadline = time.monotonic() + wait_budget
            while True:
                for key in keys:
                    hit = self._sent_card_echoes.get(key)
                    if hit is not None and self._is_contact_card_wx_msg(hit[0]):
                        msg = hit[0]
                        return msg, self.store._norm_id(msg.get("id")) or resolved_local
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None, resolved_local
                ev.clear()
                try:
                    await asyncio.wait_for(ev.wait(), timeout=min(poll_interval, remaining))
                except asyncio.TimeoutError:
                    pass
                wx_msg, resolved_local = await self._probe_sent_card_wx_msg(thread_id, local_id, server_id)
                if wx_msg is not None:
                    return wx_msg, resolved_local
        finally:
            for key in keys:
                waiters = self._sent_card_waiters.get(key)
                if waiters and ev in waiters:
                    waiters.remove(ev)
                if waiters == []:
                    self._sent_card_waiters.pop(key, None)

    async def _send_wx_card(self, chat_id: int | None, thread_id: str, contact_id: str, key: str,
                            *, user_msg_id: int | None = None) -> tuple[bool, str, dict | None]:
        self.pending_sends[thread_id] += 1
        try:
            try:
                res = await self.wx.send_contact_card(thread_id, contact_id, key)
            except WeChatError as e:
                if e.status == 400 and e.code == "invalid_request":
                    return False, "daemon 暂不支持发送名片（请将 agent-wechat 升级至 v3.9.0 及以上）", None
                reason = MEDIA_REASONS.get(e.code) or CONTACT_ERRORS.get(e.code) or e.code
                display = f"{reason}（{e.code}）" if reason != e.code else e.code
                return False, _esc(display), None
            state = res.get("state")
            if state not in SEND_OK:
                err_obj = res.get("error") if isinstance(res.get("error"), dict) else {}
                raw_reason = str(res.get("errorCode") or res.get("reason") or err_obj.get("code") or state)
                reason = MEDIA_REASONS.get(raw_reason) or CONTACT_ERRORS.get(raw_reason) or raw_reason
                display = f"{reason}（{raw_reason}）" if reason != raw_reason else raw_reason
                hint = "（结果未知，请在手机上确认，不要重复发送）" if state == "needs_review" else ""
                return False, _esc(display + hint), res
            local, server = self._extract_card_send_ids(res)
            if server:
                self.store.add_sent(thread_id, server)
            if local:
                self._delivering_wx_msgs.add(local)
            if chat_id is not None and user_msg_id is not None:
                self._record_send(chat_id, user_msg_id, thread_id, res)
            if self.cfg.bridge.mark_read_on_reply:
                try:
                    await self.wx.mark_read(thread_id)
                except Exception:
                    pass
            return True, "", res
        finally:
            self.pending_sends[thread_id] -= 1

    def _map_card_bot_msg(self, chat_id: int | None, bot_msg_id: int | None,
                          thread_id: str, res: dict | None) -> None:
        if chat_id is None or bot_msg_id is None or not isinstance(res, dict):
            return
        local, server = self._extract_card_send_ids(res)
        if not (server or local):
            return
        self.store.map_message(chat_id, "bot", bot_msg_id, thread_id, local, server)
        if chat_id < -1000000000000:
            self.store.map_message(chat_id, "user", bot_msg_id, thread_id, local, server)

    async def _build_sent_card_data(
        self,
        thread_id: str,
        contact_id: str,
        *,
        is_self: bool,
        fallback_name: str,
        local_id: str | None,
        server_id: str | None = None,
    ) -> tuple[dict, str, bytes | None, str | None]:
        """Resolve summary, remark, avatar bytes, and local message id for a WeChat contact card we just sent."""
        summary: dict = {}
        wx_msg, resolved_local = await self._fetch_sent_card_wx_msg(thread_id, local_id, server_id)
        raw_sum = wx_msg.get("summary") if isinstance(wx_msg, dict) else None
        if isinstance(raw_sum, dict) and raw_sum.get("kind") == "contact_card":
            summary = dict(raw_sum)

        target_cid = (
            str(summary.get("contactId") or "").strip()
            or (self._self_wxid if is_self else contact_id)
        )
        contact: dict = {}
        if target_cid and not is_group_id(target_cid):
            try:
                c = await self.wx.contact(target_cid)
                if isinstance(c, dict):
                    contact = c
            except (WeChatError, Exception):
                pass

        summary["kind"] = "contact_card"
        is_self_card = is_self or summary.get("isSelf") is True
        summary["isSelf"] = is_self_card
        if not summary.get("cardKind"):
            summary["cardKind"] = (
                "official_account"
                if (not is_self_card and (_is_official_account(contact) or _is_official_account(target_cid)))
                else "personal"
            )
        if not is_self_card and target_cid:
            summary.setdefault("contactId", target_cid)

        c_nick = str(contact.get("nickname") or "").strip()
        c_disp = str(contact.get("displayName") or "").strip()
        c_remark = str(contact.get("remark") or "").strip()
        c_alias = str(contact.get("alias") or "").strip()
        c_user = str(contact.get("username") or "").strip()
        c_region = format_contact_region(contact)

        if not str(summary.get("nickname") or "").strip():
            summary["nickname"] = (
                c_nick
                or c_disp
                or (fallback_name if not is_self_card else "")
                or ("我的微信名片" if is_self_card else target_cid)
            )
        if not str(summary.get("alias") or "").strip() and c_alias:
            summary["alias"] = c_alias
        if not str(summary.get("username") or "").strip() and (c_user or target_cid):
            summary["username"] = c_user or target_cid
        if not str(summary.get("region") or "").strip() and c_region:
            summary["region"] = c_region
        if not str(summary.get("region") or "").strip() and target_cid:
            if cached_reg := self._contact_card_regions.get(target_cid):
                summary["region"] = cached_reg
        elif target_cid and str(summary.get("region") or "").strip():
            self._remember_contact_region(target_cid, str(summary["region"]))
        if not str(summary.get("organization") or "").strip() and contact.get("organization"):
            summary["organization"] = str(contact["organization"]).strip()
        if not str(summary.get("certInfo") or "").strip() and contact.get("certInfo"):
            summary["certInfo"] = str(contact["certInfo"]).strip()
        if "verified" not in summary and contact.get("verified") is True:
            summary["verified"] = True

        raw_nick = _normalize_wx_text(summary.get("nickname"))
        raw_alias = str(summary.get("alias") or "").strip()
        raw_user = str(summary.get("username") or "").strip()
        remark_val = ""
        if not is_self_card and target_cid:
            for r_cand in (c_remark, self._known_remark(target_cid), self._cached_display_name(thread_id, target_cid)):
                r_clean = str(r_cand or "").strip()
                if r_clean and r_clean not in (
                    raw_nick, str(summary.get("nickname") or "").strip(), raw_alias, raw_user, target_cid, "我",
                ):
                    remark_val = r_clean
                    break

        avatar_bytes: bytes | None = None
        if resolved_local and summary.get("avatarAvailable") is True:
            async with self._media_dl_sem:
                avatar_bytes = await self.wx.card_avatar(resolved_local)
        if not avatar_bytes and target_cid and not is_group_id(target_cid):
            avatar_bytes = await self.wx.avatar(target_cid)

        return summary, remark_val, avatar_bytes, resolved_local

    @staticmethod
    def _extract_first_button_url(buttons: list | None) -> str:
        if not buttons or not buttons[0]:
            return ""
        b0 = buttons[0][0]
        return str(getattr(getattr(b0, "type", None), "url", None) or getattr(b0, "url", None) or "")

    async def on_bot_inline_query(self, event) -> None:
        """Answer internal one-shot inline queries issued by `self.user` for user-sent contact cards."""
        now = time.monotonic()
        stale = [k for k, v in self._inline_cards.items() if float(v.get("expires") or 0) < now]
        for k in stale:
            self._inline_cards.pop(k, None)
        if not self.owner_id or event.sender_id != self.owner_id:
            try:
                await event.answer([], cache_time=0, private=True)
            except Exception as e:
                log.debug("Could not reject non-owner inline query: %s", e)
            return
        tok = (getattr(event, "text", None) or "").strip()
        payload = self._inline_cards.pop(tok, None) if tok else None
        if not payload:
            try:
                await event.answer([], cache_time=0, private=True)
            except Exception as e:
                log.debug("Could not answer empty inline query: %s", e)
            return
        try:
            builder = event.builder
            if payload.get("photo") is not None:
                res = await builder.photo(
                    payload["photo"],
                    id=tok,
                    text=payload.get("caption") or "",
                    parse_mode="html",
                    buttons=payload.get("buttons"),
                )
            else:
                res = await builder.article(
                    title=payload.get("title") or "个人名片",
                    id=tok,
                    text=payload.get("caption") or "",
                    parse_mode="html",
                    link_preview=False,
                    buttons=payload.get("buttons"),
                )
            await event.answer([res], cache_time=0, private=True)
        except Exception as e:
            log.warning("Could not answer inline contact card query: %s", e)

    async def on_bot_inline_send(self, update) -> None:
        """Capture `InputBotInlineMessageID` from `UpdateBotInlineSend` (`/setinlinefeedback`) for in-place edits."""
        from .red_packets import serialize_inline_msg_id

        targets = getattr(self, "_inline_card_targets", None)
        if not isinstance(targets, dict) or not targets:
            return
        now = time.monotonic()
        stale = [k for k, v in targets.items() if float(v[3]) < now]
        for k in stale:
            targets.pop(k, None)
        uid = getattr(update, "user_id", None)
        if self.owner_id and uid is not None and int(uid) != int(self.owner_id):
            return
        tok = str(getattr(update, "id", "") or getattr(update, "query", "") or "").strip()
        if not tok:
            return
        entry = targets.pop(tok, None)
        if not entry:
            return
        msg_id = getattr(update, "msg_id", None)
        serialized = serialize_inline_msg_id(msg_id)
        if not serialized:
            return
        wx_msg, wx_thread, wx_server, _ = entry
        self.store.set_red_packet_inline_msg(
            wx_msg, serialized, wx_thread=wx_thread, wx_server=wx_server or None,
        )

    async def _upload_bot_inline_photo(
        self, card_png: bytes, chat_id: int, *, file_name: str = "contact-card.png",
    ) -> types.InputPhoto | None:
        """Upload `card_png` via `self.bot` into an `InputPhoto` suitable for `InputBotInlineResultPhoto`."""
        bot = getattr(self, "bot", None)
        if bot is None or not hasattr(bot, "upload_file") or not hasattr(bot, "get_input_entity"):
            return None
        try:
            uploaded = await bot.upload_file(card_png, file_name=file_name)
        except Exception as e:
            log.info("Could not upload card photo for inline result: %s", e)
            return None
        media = types.InputMediaUploadedPhoto(file=uploaded)
        peers: list = []
        for target in (chat_id, getattr(self, "owner_id", None)):
            if not target:
                continue
            try:
                peers.append(await bot.get_input_entity(target))
            except Exception as e:
                log.debug("Could not resolve inline upload peer %s: %s", target, e)
        peers.append(types.InputPeerSelf())
        seen_keys: set[tuple] = set()
        for peer in peers:
            key = (type(peer), getattr(peer, "user_id", None), getattr(peer, "chat_id", None),
                   getattr(peer, "channel_id", None))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            try:
                res = await bot(functions.messages.UploadMediaRequest(peer=peer, media=media))
                photo = getattr(res, "photo", None)
                if photo is not None:
                    return utils.get_input_photo(photo)
            except Exception as e:
                log.debug("UploadMediaRequest failed on peer %s: %s", type(peer).__name__, e)
        return None

    async def _send_user_inline_card(
        self,
        chat_id: int,
        *,
        card_png: bytes | None,
        caption_html: str,
        buttons: list,
        title: str,
        reply_to: int | None,
        silent: bool,
        file_name: str = "contact-card.png",
        red_packet_target: tuple[str, str, str] | None = None,
    ) -> tuple[bool, object | None]:
        """Post a user-owned card (contact, chat-history, or outgoing red packet) with real inline buttons via Bot Inline Mode.

        Returns `(True, sent_msg)` when Telegram accepted the inline send (even if `sent_msg` could not be
        extracted from updates, so callers never double-post), or `(False, None)` to fall back to direct send.
        """
        user_client = getattr(self, "user", None)
        bot_peer = getattr(self, "bot_input", None) or getattr(getattr(self, "bot_me", None), "username", None)
        if (
            user_client is None
            or not hasattr(user_client, "inline_query")
            or not bot_peer
            or not buttons
        ):
            return False, None

        input_photo: types.InputPhoto | None = None
        if card_png is not None:
            input_photo = await self._upload_bot_inline_photo(card_png, chat_id, file_name=file_name)
            if input_photo is None:
                return False, None

        tok = f"card:{secrets.token_urlsafe(12)}"
        self._inline_cards[tok] = {
            "photo": input_photo,
            "caption": caption_html,
            "buttons": buttons,
            "title": title or "个人名片",
            "expires": time.monotonic() + 60.0,
        }
        if red_packet_target is not None:
            targets = getattr(self, "_inline_card_targets", None)
            if not isinstance(targets, dict):
                targets = {}
                self._inline_card_targets = targets
            wx_msg, wx_thread, wx_server = red_packet_target
            targets[tok] = (wx_msg, wx_thread, wx_server, time.monotonic() + 120.0)
        try:
            results = await user_client.inline_query(bot_peer, tok, entity=chat_id)
            if not results:
                log.info("Inline card query returned no results; falling back to direct user send")
                return False, None
            sent = await self._send_as_user_guarded(
                chat_id,
                lambda: results[0].click(chat_id, reply_to=reply_to, silent=silent),
                has_media=input_photo is not None,
                html_text=caption_html,
                url=self._extract_first_button_url(buttons),
            )
            return True, sent
        except errors.BotInlineDisabledError:
            if not self._inline_disabled_logged:
                self._inline_disabled_logged = True
                bot_name = getattr(getattr(self, "bot_me", None), "username", None) or "your bot"
                log.warning(
                    "Telegram bot @%s does not have inline mode enabled (/setinline in @BotFather); "
                    "falling back to caption links for user-sent cards",
                    bot_name,
                )
            return False, None
        except errors.ChatSendInlineForbiddenError:
            log.info("Chat %s forbids inline bot messages; falling back to direct user send", chat_id)
            return False, None
        except errors.RPCError as e:
            if _dead_chat(e) or _topic_gone(e):
                raise
            log.info("Inline card send failed (%s); falling back to direct user send", e)
            return False, None
        except Exception as e:
            log.info("Inline card send failed (%s); falling back to direct user send", e)
            return False, None
        finally:
            self._inline_cards.pop(tok, None)

    async def _delete_card_temp_msgs(
        self, chat_id: int, cmd_msg: int | None, bot_msg_id: int | None,
    ) -> None:
        """Delete the triggering `/card` command and any bot picker/confirm message once the card is sent."""
        if isinstance(cmd_msg, int):
            user_client = getattr(self, "user", None)
            if not self.bot_only and user_client is not None and hasattr(user_client, "delete_messages"):
                try:
                    await user_client.delete_messages(chat_id, [cmd_msg])
                except Exception as e:
                    log.debug("Could not delete /card command message %s via user client in %s: %s", cmd_msg, chat_id, e)
            else:
                try:
                    await self.bot.delete_messages(chat_id, [cmd_msg])
                except Exception as e:
                    log.debug("Could not delete /card command message %s via bot in %s: %s", cmd_msg, chat_id, e)
        if isinstance(bot_msg_id, int) and (not self.bot_only or bot_msg_id != cmd_msg):
            try:
                await self.bot.delete_messages(chat_id, [bot_msg_id])
            except Exception as e:
                log.debug("Could not delete /card UI message %s via bot in %s: %s", bot_msg_id, chat_id, e)

    async def _deliver_sent_contact_card(
        self,
        chat_id: int,
        thread_id: str,
        contact_id: str,
        res: dict | None,
        *,
        is_self: bool = False,
        fallback_name: str = "",
        cmd_msg: int | None = None,
        bot_msg_id: int | None = None,
    ) -> list:
        """Delete temporary `/card` UI messages and post the rendered contact card owned by the user."""
        local_id, server_id = self._extract_card_send_ids(res)
        resolved_local: str | None = local_id
        try:
            summary, remark_val, avatar_bytes, resolved_local = await self._build_sent_card_data(
                thread_id, contact_id, is_self=is_self, fallback_name=fallback_name,
                local_id=local_id, server_id=server_id,
            )
            if resolved_local:
                self._delivering_wx_msgs.add(resolved_local)
            res_eff = (
                {**(res or {}), "localMessageId": resolved_local}
                if (resolved_local and (not isinstance(res, dict) or not res.get("localMessageId")))
                else res
            )

            card_png: bytes | None = None
            if self.cfg.bridge.link_card_images:
                card_png = await asyncio.to_thread(
                    cards.render_contact_card,
                    card_kind=str(summary.get("cardKind") or ""),
                    nickname=_normalize_wx_text(summary.get("nickname")),
                    remark=remark_val,
                    alias=str(summary.get("alias") or "").strip(),
                    username=str(summary.get("username") or "").strip(),
                    region=_normalize_wx_text(summary.get("region")),
                    organization=_normalize_wx_text(summary.get("organization")),
                    cert_info=_normalize_wx_text(summary.get("certInfo")),
                    verified=summary.get("verified") is True,
                    is_self=summary.get("isSelf") is True,
                    avatar_bytes=avatar_bytes,
                )
                self._schedule_card_cache_clear()

            card_tail = contact_card_caption_tail(summary)
            target_cid = str(summary.get("contactId") or "").strip()
            card_title = _normalize_wx_text(summary.get("nickname")) or "个人名片"

            top = self._topic_for(chat_id, thread_id)
            silent = self.cfg.bridge.outgoing_silent
            user_client = getattr(self, "user", None)
            use_user = (
                not self.bot_only
                and user_client is not None
                and hasattr(user_client, "send_file")
                and hasattr(user_client, "send_message")
            )

            wx_msg_like = {"id": resolved_local or "", "threadId": thread_id, "summary": summary}
            card_buttons = await self._contact_card_buttons(wx_msg_like)
            jump_url = self._extract_first_button_url(card_buttons)
            jump_html = f'<a href="{_esc(jump_url)}"><b>💬 打开聊天</b></a>' if jump_url else ""
            fallback_caption_html = "\n".join(line for line in (card_tail, jump_html) if line)
            caption_html = card_tail

            await self._delete_card_temp_msgs(chat_id, cmd_msg, bot_msg_id)

            sent_msgs: list = []
            sent_by_user = False
            inline_sent = False

            def _resolve_remark(cid: str) -> str:
                if cid == target_cid and remark_val:
                    return remark_val
                return self._cached_display_name(thread_id, cid)

            if use_user:
                sent_by_user = True
                if card_buttons:
                    if card_png:
                        cap_parts = _chunks(card_tail, TG_CAPTION_LIMIT, rest_size=TG_TEXT_LIMIT) if card_tail else [""]
                        inline_sent, first_inline = await self._send_user_inline_card(
                            chat_id,
                            card_png=card_png,
                            caption_html=cap_parts[0],
                            buttons=card_buttons,
                            title=card_title,
                            reply_to=top,
                            silent=silent,
                        )
                        if inline_sent:
                            if first_inline is not None:
                                sent_msgs.append(first_inline)
                            for extra in cap_parts[1:]:
                                sent_msgs.append(await self._send_as_user_guarded(
                                    chat_id,
                                    lambda p=extra: user_client.send_message(
                                        chat_id, p, parse_mode="html", reply_to=top, silent=silent, link_preview=False,
                                    ),
                                    has_media=False,
                                    html_text=extra,
                                    url=jump_url,
                                ))
                    else:
                        text_body = format_wx_summary(summary, direction="outgoing", resolve_name=_resolve_remark)
                        if not text_body:
                            text_body = "🪪 <b>个人名片</b>"
                        parts = _chunks(text_body)
                        if len(parts) == 1:
                            inline_sent, first_inline = await self._send_user_inline_card(
                                chat_id,
                                card_png=None,
                                caption_html=parts[0],
                                buttons=card_buttons,
                                title=card_title,
                                reply_to=top,
                                silent=silent,
                            )
                            if inline_sent and first_inline is not None:
                                sent_msgs.append(first_inline)

                if not inline_sent and card_png:
                    card_media = Media(card_png, "image/png", "contact-card.png")
                    try:
                        cap_parts = (
                            _chunks(fallback_caption_html, TG_CAPTION_LIMIT, rest_size=TG_TEXT_LIMIT)
                            if fallback_caption_html else [""]
                        )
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
                                url=jump_url,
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
                                    url=jump_url,
                                ))
                        except errors.RPCError as e:
                            if _dead_chat(e) or _topic_gone(e):
                                raise
                            log.info("Telegram refused user-sent contact card photo (%s); falling back to text", e)
                    finally:
                        card_media.close()
                if not inline_sent and not sent_msgs:
                    text_body = format_wx_summary(summary, direction="outgoing", resolve_name=_resolve_remark)
                    if not text_body:
                        text_body = "🪪 <b>个人名片</b>"
                    if jump_html:
                        text_body = f"{text_body}\n{jump_html}"
                    for part in _chunks(text_body):
                        sent_msgs.append(await self._send_as_user_guarded(
                            chat_id,
                            lambda p=part: user_client.send_message(
                                chat_id, p, parse_mode="html", reply_to=top, silent=silent, link_preview=False,
                            ),
                            has_media=False,
                            html_text=part,
                            url=jump_url,
                        ))
            else:
                if card_png:
                    card_media = Media(card_png, "image/png", "contact-card.png")
                    try:
                        cap_parts = _chunks(caption_html, TG_CAPTION_LIMIT, rest_size=TG_TEXT_LIMIT) if caption_html else [""]
                        kw_b = dict(
                            caption=cap_parts[0] or None,
                            parse_mode="html",
                            reply_to=top,
                            silent=silent,
                            force_document=False,
                            buttons=card_buttons,
                        )
                        try:
                            first_card = await self.bot.send_file(chat_id, card_media.tg_file(), **kw_b)
                            sent_msgs.append(first_card)
                            for extra in cap_parts[1:]:
                                sent_msgs.append(await self.bot.send_message(
                                    chat_id, extra, parse_mode="html", reply_to=top, silent=silent, link_preview=False,
                                ))
                        except BotApiFileTooBigError:
                            log.info("Contact card photo exceeded Bot API size limit; falling back to text")
                        except errors.RPCError as e:
                            if _dead_chat(e) or _topic_gone(e):
                                raise
                            if card_buttons:
                                b0 = card_buttons[0][0]
                                url = getattr(getattr(b0, "type", None), "url", None) or getattr(b0, "url", None) or ""
                                lbl = getattr(b0, "text", "") or "💬 打开聊天"
                                link_line = f'<a href="{_esc(url)}"><b>{_esc(lbl)}</b></a>' if url else ""
                                fb_cap = "\n".join(line for line in (caption_html, link_line) if line)
                                kw_b["buttons"] = None
                                kw_b["caption"] = fb_cap or None
                                try:
                                    sent_msgs.append(await self.bot.send_file(chat_id, card_media.tg_file(), **kw_b))
                                except errors.RPCError as e2:
                                    if _dead_chat(e2) or _topic_gone(e2):
                                        raise
                                    log.info("Telegram refused bot contact card photo (%s); falling back to text", e2)
                            else:
                                log.info("Telegram refused bot contact card photo (%s); falling back to text", e)
                    finally:
                        card_media.close()
                if not sent_msgs:
                    text_body = format_wx_summary(summary, direction="outgoing", resolve_name=_resolve_remark)
                    if not text_body:
                        text_body = "🪪 <b>个人名片</b>"
                    parts = _chunks(text_body)
                    for idx, part in enumerate(parts):
                        sent_msgs.append(await self.bot.send_message(
                            chat_id, part, parse_mode="html", reply_to=top, silent=silent,
                            buttons=card_buttons if (card_buttons and idx == len(parts) - 1) else None,
                            link_preview=False,
                        ))

            if sent_msgs:
                for m in sent_msgs:
                    if sent_by_user:
                        self._pair_tg_user_msg(chat_id, _tg_msg_fingerprint(m), user_id=m.id)
                        self._record_send(chat_id, m.id, thread_id, res_eff or {}, tg_msg_obj=m)
                    else:
                        self._map_card_bot_msg(chat_id, getattr(m, "id", None), thread_id, res_eff)
                        self._index_tg_fwd_msg(
                            chat_id, "bot", m, thread_id, resolved_local, server_id, sender_kind="bot",
                        )
                        if not self.bot_only:
                            self._pair(chat_id, _fingerprint(m), bot=(thread_id, resolved_local, server_id))
            elif not inline_sent and cmd_msg is not None and res_eff:
                self._record_send(chat_id, cmd_msg, thread_id, res_eff)
            return sent_msgs
        finally:
            if local_id:
                self._delivering_wx_msgs.discard(local_id)
            if resolved_local and resolved_local != local_id:
                self._delivering_wx_msgs.discard(resolved_local)

    async def cmd_card(self, chat_id: int, reply_to: int | None, user_msg_id: int | None,
                       thread_id: str, arg: str) -> None:
        async def say(text: str, buttons=None):
            return await self.bot.send_message(
                chat_id, text, parse_mode="html", reply_to=reply_to, buttons=buttons, link_preview=False,
            )

        if not self.wx_ready:
            await say("🔐 微信尚未登录，登录后再发送名片。")
            return
        q = arg.strip()
        key = f"tg-card-{chat_id}-{user_msg_id if user_msg_id is not None else secrets.token_hex(4)}"
        if q.lower() in ("me", "self") or q in ("我", "自己", "本人"):
            ok, err, res = await self._send_wx_card(chat_id, thread_id, "self", key)
            if not ok:
                await say(f"⚠️ 发送名片失败：{err}")
                return
            await self._deliver_sent_contact_card(
                chat_id, thread_id, "self", res, is_self=True, fallback_name="我的微信名片", cmd_msg=user_msg_id,
            )
            return

        if q and " " not in q and q.startswith(("wxid_", "gh_")):
            name = self._known_remark(q)
            if not name:
                try:
                    c = await self.wx.contact(q)
                    name = str(c.get("displayName") or c.get("remark") or c.get("nickname") or "").strip()
                except WeChatError:
                    name = ""
            ok, err, res = await self._send_wx_card(chat_id, thread_id, q, key)
            if not ok:
                await say(f"⚠️ 发送名片失败：{err}")
                return
            await self._deliver_sent_contact_card(
                chat_id, thread_id, q, res, is_self=False, fallback_name=name or q, cmd_msg=user_msg_id,
            )
            return

        if q and (_is_openim(q) or is_group_id(q) or q.endswith("@stranger")):
            await say("⚠️ 微信名片发送仅支持<b>个人好友、公众号或本人</b>，不支持群聊或企业微信联系人。")
            return

        cands = await self._card_share_candidates(q, limit=7 if not q else 8)
        if not q:
            buttons: list[list] = [[
                Button.inline(
                    "🪪 发送我的名片",
                    self._make_ui_token({
                        "action": "ct_card_send", "chat_id": chat_id, "thread_id": thread_id,
                        "contact_id": "self", "name": "我的微信名片", "is_self": True, "cmd_msg": user_msg_id,
                    }),
                )
            ]]
            for c in cands:
                icon = "📰" if c["is_oa"] else "👤"
                buttons.append([Button.inline(
                    f"{icon} {c['name'][:24]}",
                    self._make_ui_token({
                        "action": "ct_card_send", "chat_id": chat_id, "thread_id": thread_id,
                        "contact_id": c["id"], "name": c["name"], "cmd_msg": user_msg_id,
                    }),
                )])
            buttons.append([Button.inline("❌ 取消", self._make_ui_token({"action": "cancel"}))])
            await say(
                "🪪 <b>向当前会话发送微信名片</b>\n\n"
                "请点选要发送的名片（也可发 <code>/card 关键词</code> 搜索好友或公众号，"
                "或发 <code>/card me</code> 直接发送自己的名片）：",
                buttons=buttons,
            )
            return

        if not cands:
            await say(
                f"没有找到匹配「{_esc(q)}」的可分享微信好友或公众号。\n"
                "💡 发送自己的名片请发 <code>/card me</code>，也可直接发 <code>/card wxid_xxx</code>。"
            )
            return

        if len(cands) == 1:
            c = cands[0]
            buttons = [[
                Button.inline(
                    f"🪪 发送 {c['name'][:18]}",
                    self._make_ui_token({
                        "action": "ct_card_send", "chat_id": chat_id, "thread_id": thread_id,
                        "contact_id": c["id"], "name": c["name"], "cmd_msg": user_msg_id,
                    }),
                ),
                Button.inline("❌ 取消", self._make_ui_token({"action": "cancel"})),
            ]]
            await say(
                f"🪪 确认向当前会话发送 <b>{_esc(c['name'])}</b>（<code>{_esc(c['id'])}</code>）的微信名片？",
                buttons=buttons,
            )
            return

        buttons = [
            [Button.inline(
                f"{'📰' if c['is_oa'] else '👤'} {c['name'][:24]}",
                self._make_ui_token({
                    "action": "ct_card_send", "chat_id": chat_id, "thread_id": thread_id,
                    "contact_id": c["id"], "name": c["name"], "cmd_msg": user_msg_id,
                }),
            )]
            for c in cands
        ]
        buttons.append([Button.inline("❌ 取消", self._make_ui_token({"action": "cancel"}))])
        await say(f"🪪 找到多个匹配「<b>{_esc(q)}</b>」的联系人，请点选要发送的名片：", buttons=buttons)

    async def _ui_card_send(self, event, p: dict) -> None:
        thread_id = p["thread_id"]
        contact_id = p["contact_id"]
        name = p.get("name") or contact_id
        is_self = bool(p.get("is_self"))
        cmd_msg = p.get("cmd_msg")
        chat_id = p.get("chat_id") if p.get("chat_id") is not None else getattr(event, "chat_id", None)
        bot_msg_id = (
            getattr(event, "message_id", None)
            or getattr(event, "msg_id", None)
            or getattr(getattr(event, "message", None), "id", None)
        )
        await event.answer("正在发送名片…")
        key = f"tg-card-ui-{_digest(thread_id, contact_id, p.get('nonce') or id(p))}"
        ok, err, res = await self._send_wx_card(chat_id, thread_id, contact_id, key)
        if not ok:
            await self._edit_ui_msg(event, f"⚠️ 发送名片失败：{err}")
            return
        if chat_id is None:
            return
        await self._deliver_sent_contact_card(
            chat_id, thread_id, contact_id, res,
            is_self=is_self,
            fallback_name=name,
            cmd_msg=cmd_msg if isinstance(cmd_msg, int) else None,
            bot_msg_id=bot_msg_id if isinstance(bot_msg_id, int) else None,
        )
